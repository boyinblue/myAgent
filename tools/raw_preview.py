#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RAW 파일 내장 미리보기 JPEG 추출·짝 JPG 생성 유틸리티.

myAgent 사진 인덱서(photo_index.py)와 대시보드(photos.py)는 RAW 원본(ARW·CR2·CR3·NEF·DNG·ORF·RW2)을
직접 디코딩하지 않고 이 모듈로 미리보기 JPEG 을 얻습니다.

짝 JPG 규칙
- RAW 와 같은 폴더에 같은 이름(대소문자 무시)의 .jpg/.jpeg 가 있으면 그 파일을 그대로 씁니다(덮어쓰지 않음).
- 없으면 RAW 에 들어 있는 가장 큰 미리보기 JPEG(PreviewImage / JpgFromRaw / JPEG strip)를 꺼내
  `{원본폴더}/{stem}.jpg` 로 저장합니다. 원본 RAW 는 절대 수정·삭제하지 않습니다.
- 추출한 JPEG 에는 RAW 의 EXIF(촬영일·카메라·방향·노출·GPS 등)를 다시 넣어, 짝 JPG 만 열어도
  촬영 정보가 그대로 남게 합니다.

추출 방법(가벼운 순서)
1. TIFF/IFD 구조 파싱(순수 Python): 0x0201/0x0202 JPEGInterchangeFormat, JPEG strip(0x0111/0x0117,
   compression 6·7), 0x0096 JpgFromRaw, SubIFD(0x014A) 까지 따라가 가장 큰 JPEG 선택.
2. 파일 안의 JPEG 스트림 훑기(순수 Python): CR3(ISO BMFF)·ORF·RW2 처럼 IFD 구조가 다른 형식용.
3. exiftool · rawpy · dcraw 보조 추출(설치돼 있을 때만).

사용법:
    python tools/raw_preview.py <RAW 파일> [--output out.jpg] [--info]
"""
from __future__ import annotations

import io
import os
import shutil
import struct
import subprocess
import sys
import threading
from pathlib import Path

# 기존 photo_index.py 의 RAW 확장자 목록에 Canon CR3 를 더했습니다.
RAW_EXTENSIONS = frozenset({".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2"})
JPEG_PAIR_EXTENSIONS = (".jpg", ".jpeg", ".jfif")

# TIFF 계열 매직: 42=TIFF/DNG/CR2/NEF/ARW, 0x4F52·0x5352=Olympus ORF(IIRO/IIRS), 0x55=Panasonic RW2(IIU)
_TIFF_MAGICS = frozenset({42, 0x4F52, 0x5352, 0x55})
_IFD_ENTRY_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8,
                    13: 4, 16: 8, 17: 8, 18: 8}
_MAX_IFD_ENTRIES = 4096
_MAX_IFD_COUNT = 64
_SOI = b"\xff\xd8\xff"


class RawPreviewError(Exception):
    """RAW 파일에서 내장 미리보기 JPEG 을 찾지 못했을 때."""


def is_raw_path(path) -> bool:
    return Path(path).suffix.lower() in RAW_EXTENSIONS


# ---------------------------------------------------------------- 짝 JPG 찾기/생성

def find_paired_jpeg(raw_path):
    """RAW 와 같은 폴더의 같은 이름(대소문자 무시) .jpg/.jpeg/.jfif 를 돌려줍니다. 없으면 None.

    .jpg → .jpeg → .jfif 순으로, 소문자 .jpg 를 먼저 고릅니다 (결정적 순서).
    """
    raw_path = Path(raw_path)
    folder = raw_path.parent
    stem = raw_path.stem.lower()
    # 빠른 경로: 흔한 대소문자 조합을 먼저 확인
    for ext in (".jpg", ".JPG", ".jpeg", ".JPEG", ".Jpg", ".Jpeg", ".jfif", ".JFIF", ".Jfif"):
        cand = folder / (raw_path.stem + ext)
        try:
            if cand.is_file() and cand.name != raw_path.name:
                return cand
        except OSError:
            continue
    # 폴더를 훑어 대소문자까지 무시하고 맞춤
    matches = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                p = Path(entry.path)
                if p.suffix.lower() in JPEG_PAIR_EXTENSIONS and p.stem.lower() == stem:
                    matches.append(p)
    except OSError:
        return None
    if not matches:
        return None
    matches.sort(key=lambda p: (p.suffix != ".jpg", p.suffix != ".jpeg", p.suffix != ".jfif", p.name))
    return matches[0]


def ensure_paired_jpeg(raw_path, *, with_exif=True):
    """RAW 의 짝 JPG 경로를 돌려주고, 없으면 내장 미리보기로 `{stem}.jpg` 를 만듭니다.

    - 이미 같은 이름의 .jpg/.jpeg/.jfif 가 있으면 그대로 두고(덮어쓰지 않음) 그 경로를 돌려줍니다.
    - 원본 RAW 는 읽기만 합니다.
    - 실패하면 RawPreviewError(미리보기를 찾지 못함) 또는 OSError(쓰기 실패)를 냅니다.
    """
    raw_path = Path(raw_path)
    existing = find_paired_jpeg(raw_path)
    if existing is not None:
        return existing
    blob = extract_preview_jpeg(raw_path, with_exif=with_exif)
    dest = raw_path.with_suffix(".jpg")
    folder = dest.parent
    tmp = folder / f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(blob)
        try:
            # 기존 파일이 있으면 덮어쓰지 않도록 하드링크로 원자적 생성 (이미 있으면 FileExistsError)
            os.link(tmp, dest)
        except FileExistsError:
            return find_paired_jpeg(raw_path) or dest
        except OSError:
            # 하드링크를 지원하지 않는 파일시스템: O_EXCL 로 직접 생성 (역시 덮어쓰지 않음)
            try:
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError:
                return find_paired_jpeg(raw_path) or dest
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    try:   # 짝 JPG 의 수정시각을 RAW 원본과 맞춰 둡니다 (날짜 추정·정렬에 원본 시각 유지)
        st = raw_path.stat()
        os.utime(dest, (st.st_atime, st.st_mtime))
    except OSError:
        pass
    return dest


# ---------------------------------------------------------------- TIFF / JPEG 구조 읽기

def _tiff_entries(data, endian, offset):
    """TIFF IFD 하나를 읽어 (entries, next_ifd_offset). entries: [{tag,type,count,value}]."""
    if offset <= 0 or offset + 2 > len(data):
        return None, 0
    n = struct.unpack_from(endian + "H", data, offset)[0]
    if n <= 0 or n > _MAX_IFD_ENTRIES:
        return None, 0
    entries = []
    pos = offset + 2
    for _ in range(n):
        if pos + 12 > len(data):
            break
        tag, typ, count = struct.unpack_from(endian + "HHI", data, pos)
        unit = _IFD_ENTRY_SIZES.get(typ)
        if unit is None or count > (1 << 24):
            pos += 12
            continue
        size = unit * count
        if size <= 4:
            raw = data[pos + 8:pos + 8 + size]
        else:
            voff = struct.unpack_from(endian + "I", data, pos + 8)[0]
            raw = data[voff:voff + size] if 0 < voff < len(data) else b""
        entries.append({"tag": tag, "type": typ, "count": count, "value": raw})
        pos += 12
    nxt = struct.unpack_from(endian + "I", data, pos)[0] if pos + 4 <= len(data) else 0
    return entries, nxt


def _entry_ints(entry, endian):
    """SHORT/LONG 등의 정수 배열 값을 list[int] 로."""
    fmt = {1: "B", 3: "H", 4: "I", 6: "b", 8: "h", 9: "i", 13: "I", 16: "Q", 17: "q", 18: "Q"}.get(entry["type"])
    if not fmt:
        return []
    unit = struct.calcsize(fmt)
    val = entry["value"]
    cnt = min(entry["count"], len(val) // unit)
    if cnt <= 0:
        return []
    return list(struct.unpack_from(endian + fmt * cnt, val, 0))


def _jpeg_end_from_soi(data, start):
    """start 의 FFD8FF 부터 시작하는 JPEG 의 EOI(FFD9) 다음 위치. 잘못됐으면 None."""
    if data[start:start + 3] != _SOI:
        return None
    n = len(data)
    i = start + 2
    while i + 1 < n:
        if data[i] != 0xFF:
            return None
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker == 0xD9:            # EOI
            return i
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:   # TEM / SOI / RSTn
            continue
        if i + 2 > n:
            return None
        ln = struct.unpack_from(">H", data, i)[0]
        if ln < 2 or i + ln > n:
            return None
        i += ln
        if marker == 0xDA:            # SOS 뒤 엔트로피 데이터: 다음 마커까지 훑음
            while i + 1 < n:
                if data[i] != 0xFF:
                    i += 1
                    continue
                nb = data[i + 1]
                if nb == 0x00 or 0xD0 <= nb <= 0xD7:
                    i += 2
                    continue
                if nb == 0xFF:
                    i += 1
                    continue
                break
    return None


def _image_size(blob):
    """JPEG 바이트의 (width, height). JPEG 가 아니거나 머리말을 못 읽으면 None."""
    from PIL import Image
    try:
        with Image.open(io.BytesIO(blob)) as im:
            if (im.format or "").upper() not in ("JPEG", "MPO"):
                return None
            return im.size
    except Exception:
        return None


def _pick_best_jpeg(candidates):
    """후보 (label, blob) 중 해상도(면적)가 가장 큰 것을 고르고 실제로 끝까지 디코딩되는지 확인."""
    from PIL import Image
    scored = []
    for label, blob in candidates:
        if not blob or blob[:3] != _SOI:
            continue
        size = _image_size(blob)
        if not size:
            continue
        scored.append((size[0] * size[1], len(blob), label, blob, size))
    if not scored:
        return None
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    for area, length, label, blob, size in scored:
        try:
            with Image.open(io.BytesIO(blob)) as im:
                im.load()
        except Exception:
            continue
        return blob, {"width": size[0], "height": size[1], "source": label, "bytes": len(blob)}
    return None


def _slice_jpeg(data, offset, length):
    """offset·length 로 잘라 JPEG SOI~EOI 만 정확히 남깁니다."""
    if not (0 < offset < len(data)):
        return b""
    end = offset + length if length and length > 0 else len(data)
    end = min(end, len(data))
    blob = data[offset:end]
    if blob[:3] != _SOI:
        return b""
    eoi = _jpeg_end_from_soi(blob, 0)
    if eoi:
        blob = blob[:eoi]
    return blob


def _tiff_jpeg_candidates(data, endian, ifd0):
    """TIFF 계열 RAW 의 IFD 들을 따라가며 JPEGInterchangeFormat·JPEG strip·JpgFromRaw 후보 수집."""
    out = []
    seen = set()
    queue = [ifd0]
    while queue and len(seen) < _MAX_IFD_COUNT:
        off = queue.pop(0)
        if not off or off in seen or off < 8 or off >= len(data):
            continue
        seen.add(off)
        entries, nxt = _tiff_entries(data, endian, off)
        if not entries:
            continue
        by_tag = {}
        for e in entries:
            by_tag.setdefault(e["tag"], e)
        # 1) JPEGInterchangeFormat(0x0201) / Length(0x0202) — Sony ARW 의 PreviewImage, 썸네일 등
        if 0x0201 in by_tag and 0x0202 in by_tag:
            offs = _entry_ints(by_tag[0x0201], endian)
            lens = _entry_ints(by_tag[0x0202], endian)
            if offs and lens:
                blob = _slice_jpeg(data, offs[0], lens[0])
                if blob:
                    out.append((f"JPEGInterchangeFormat(IFD@{off})", blob))
        # 2) JPEG 압축(6·7) strip — DNG PreviewImage·CR2/NEF·ORF 미리보기
        comp = _entry_ints(by_tag[0x0103], endian) if 0x0103 in by_tag else []
        if 0x0111 in by_tag and 0x0117 in by_tag and (not comp or comp[0] in (6, 7)):
            offs = _entry_ints(by_tag[0x0111], endian)
            lens = _entry_ints(by_tag[0x0117], endian)
            if offs and lens and len(offs) == len(lens):
                blob = b"".join(_slice_jpeg(data, o, l) or data[o:o + l]
                                for o, l in zip(offs, lens) if 0 < o < len(data))
                if blob[:3] == _SOI:
                    eoi = _jpeg_end_from_soi(blob, 0)
                    if eoi:
                        blob = blob[:eoi]
                    out.append((f"JPEG strip(IFD@{off})", blob))
        # 3) JpgFromRaw(0x0096) — 값이 JPEG 바이트인 경우와 오프셋인 경우 모두
        if 0x0096 in by_tag:
            e = by_tag[0x0096]
            val = e["value"]
            if val[:3] == _SOI:
                blob = val
                eoi = _jpeg_end_from_soi(blob, 0)
                out.append(("JpgFromRaw(0x0096)", blob[:eoi] if eoi else blob))
            elif e["type"] in (3, 4, 13):
                offs = _entry_ints(e, endian)
                for o in offs[:1]:
                    if 0 < o < len(data):
                        end = _jpeg_end_from_soi(data, o)
                        if end:
                            out.append(("JpgFromRaw(0x0096)", data[o:end]))
        # 다음 IFD 와 SubIFD(0x014A) 를 이어서 확인
        if nxt:
            queue.append(nxt)
        if 0x014A in by_tag:
            queue.extend(_entry_ints(by_tag[0x014A], endian)[:16])
    return out


def _scan_jpeg_streams(data):
    """파일 전체에서 JPEG 스트림(SOI~EOI)을 훑어 찾음 — CR3·ORF·RW2 등 비표준 IFD 대비."""
    out = []
    pos = 0
    n = len(data)
    while pos < n - 3:
        i = data.find(_SOI, pos)
        if i < 0:
            break
        end = _jpeg_end_from_soi(data, i)
        if end and end - i >= 256:
            out.append((f"scan@{i}", data[i:end]))
            pos = end
        else:
            pos = i + 3
    return out


def _external_candidates(raw_path):
    """exiftool · rawpy · dcraw 가 설치돼 있을 때만 보조로 미리보기를 꺼냅니다."""
    out = []
    exiftool = shutil.which("exiftool")
    if exiftool:
        for tag in ("PreviewImage", "JpgFromRaw", "ThumbnailImage"):
            try:
                res = subprocess.run([exiftool, "-b", f"-{tag}", str(raw_path)],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
            except Exception:
                continue
            if res.returncode == 0 and res.stdout[:3] == _SOI:
                out.append((f"exiftool:{tag}", res.stdout))
    try:
        import rawpy  # noqa: F401
    except Exception:
        rawpy = None
    if rawpy is not None:
        try:
            with rawpy.imread(str(raw_path)) as raw:
                thumb = raw.extract_thumb()
            if getattr(thumb, "format", None) == rawpy.ThumbFormat.JPEG and bytes(thumb.data)[:3] == _SOI:
                out.append(("rawpy", bytes(thumb.data)))
        except Exception:
            pass
    dcraw = shutil.which("dcraw")
    if dcraw:
        try:
            res = subprocess.run([dcraw, "-e", "-c", str(raw_path)],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
            if res.returncode == 0 and res.stdout[:3] == _SOI:
                out.append(("dcraw", res.stdout))
        except Exception:
            pass
    return out


# ---------------------------------------------------------------- EXIF 보존

def _exif_tiff_from_raw(data, endian, ifd0_offset):
    """RAW 의 IFD0·ExifIFD·GPS IFD 에서 JPEG EXIF 에 넣을 표준 태그만 골라 TIFF 바이트로 만듭니다."""
    try:
        import photo_index as pix   # 같은 tools 폴더의 EXIF 구성 도우미 재사용 (순환 import 없음: 지연 import)
    except Exception:
        return b""
    try:
        ifd0, _ = pix._tiff_entries(data, endian, ifd0_offset)
        if not ifd0:
            return b""
        keep_ifd0 = {0x010E, 0x010F, 0x0110, 0x0112, 0x011A, 0x011B, 0x0128, 0x0131, 0x0132,
                     0x013B, 0x8298, 0x9C9B, 0x9C9C, 0x9C9D, 0x9C9E, 0x9C9F}
        exif_entries, _ = pix._tiff_entries(data, endian, pix._ifd_pointer(ifd0, pix.TAG_IFD_EXIF, endian))
        gps_entries, _ = pix._tiff_entries(data, endian, pix._ifd_pointer(ifd0, pix.TAG_IFD_GPS, endian))
        skip_exif = {0x927C, 0xA005, 0xEA1C, 0xEA1D}   # MakerNote(RAW 전용·큰 값)·Interop·Padding
        f0 = [e for e in ifd0 if e["tag"] in keep_ifd0 and len(e["value"]) <= 4096]
        fe = [e for e in exif_entries if e["tag"] not in skip_exif and len(e["value"]) <= 4096]
        fg = [e for e in gps_entries if len(e["value"]) <= 4096]
        if not (f0 or fe or fg):
            return b""
        # IFD0 의 DateTime(0x0132) 밖에 없고 DateTimeOriginal 이 비면 촬영일로 읽히게 옮겨 담지 않습니다
        # (원본에 있는 태그만 그대로 보존).
        tiff = pix._compose_tiff(endian, f0, fe, fg, [], [], b"")
        if len(tiff) + 16 > 0xFFFF:
            return b""
        return tiff
    except Exception:
        return b""


def _embed_raw_exif(raw_path, blob, data, endian, ifd0_offset):
    tiff = _exif_tiff_from_raw(data, endian, ifd0_offset)
    if not tiff:
        return blob
    try:
        import photo_index as pix
        return pix._jpeg_with_exif(blob, tiff)
    except Exception:
        return blob


# ---------------------------------------------------------------- 공개 API

def extract_preview_jpeg(raw_path, *, with_exif=True):
    """RAW 파일에서 내장 미리보기 JPEG 바이트(가장 큰 해상도)를 꺼냅니다.

    with_exif=True 면 RAW 의 EXIF 를 JPEG APP1 로 되넣습니다.
    찾지 못하면 RawPreviewError.
    """
    raw_path = Path(raw_path)
    data = raw_path.read_bytes()
    endian = ifd0_offset = None
    candidates = []
    if data[:2] in (b"II", b"MM"):
        endian = "<" if data[:2] == b"II" else ">"
        if len(data) >= 8:
            magic = struct.unpack_from(endian + "H", data, 2)[0]
            if magic in _TIFF_MAGICS:
                ifd0_offset = struct.unpack_from(endian + "I", data, 4)[0]
                candidates.extend(_tiff_jpeg_candidates(data, endian, ifd0_offset))
    best = _pick_best_jpeg(candidates)
    if best is None:
        # TIFF IFD 에서 못 찾았으면 파일 안 JPEG 스트림을 훑고, 그래도 없으면 보조 도구
        best = _pick_best_jpeg(_scan_jpeg_streams(data))
    if best is None:
        best = _pick_best_jpeg(_external_candidates(raw_path))
    if best is None:
        raise RawPreviewError(f"{raw_path.name}: 내장 미리보기 JPEG 을 찾지 못했습니다")
    blob, _info = best
    if with_exif and endian and ifd0_offset:
        blob = _embed_raw_exif(raw_path, blob, data, endian, ifd0_offset)
    return blob


def probe_preview(raw_path, *, with_exif=False):
    """미리보기 정보 {width, height, source, bytes}. 찾지 못하면 RawPreviewError."""
    raw_path = Path(raw_path)
    data = raw_path.read_bytes()
    endian = ifd0_offset = None
    candidates = []
    if data[:2] in (b"II", b"MM") and len(data) >= 8:
        endian = "<" if data[:2] == b"II" else ">"
        magic = struct.unpack_from(endian + "H", data, 2)[0]
        if magic in _TIFF_MAGICS:
            ifd0_offset = struct.unpack_from(endian + "I", data, 4)[0]
            candidates.extend(_tiff_jpeg_candidates(data, endian, ifd0_offset))
    best = _pick_best_jpeg(candidates) or _pick_best_jpeg(_scan_jpeg_streams(data)) \
        or _pick_best_jpeg(_external_candidates(raw_path))
    if best is None:
        raise RawPreviewError(f"{raw_path.name}: 내장 미리보기 JPEG 을 찾지 못했습니다")
    return dict(best[1])


def open_preview_image(raw_path):
    """RAW 의 미리보기 PIL Image 를 엽니다.

    같은 폴더에 짝 JPG(.jpg/.jpeg, 대소문자 무시)가 있으면 그것을 먼저 열고,
    없거나 열지 못하면 내장 미리보기 JPEG 을 메모리에서 엽니다 (파일을 새로 쓰지 않음).
    """
    from PIL import Image
    raw_path = Path(raw_path)
    pair = find_paired_jpeg(raw_path)
    if pair is not None:
        try:
            return Image.open(pair)
        except Exception:
            pass
    blob = extract_preview_jpeg(raw_path, with_exif=True)
    return Image.open(io.BytesIO(blob))


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("raw", help="RAW 파일 경로 (.ARW .CR2 .CR3 .NEF .DNG .ORF .RW2)")
    parser.add_argument("--output", "-o", help="미리보기 JPEG 저장 경로 (없으면 --info 만)")
    parser.add_argument("--info", action="store_true", help="해상도·크기 정보만 출력")
    parser.add_argument("--no-exif", action="store_true", help="EXIF 를 넣지 않음")
    args = parser.parse_args(argv)
    raw = Path(args.raw)
    if not raw.is_file():
        print(f"[!] 파일이 없습니다: {raw}", file=sys.stderr)
        return 1
    try:
        if args.info and not args.output:
            info = probe_preview(raw)
            print(f"{raw.name}: {info['width']}x{info['height']} · {info['bytes']:,}바이트 · {info['source']}")
            return 0
        blob = extract_preview_jpeg(raw, with_exif=not args.no_exif)
        out = Path(args.output) if args.output else raw.with_suffix(".jpg")
        if out.exists():
            print(f"[!] 이미 파일이 있습니다 (덮어쓰지 않음): {out}", file=sys.stderr)
            return 2
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(blob)
        info = _pick_best_jpeg([("out", blob)])
        dims = f"{info[1]['width']}x{info[1]['height']}" if info else "?"
        print(f"[+] {out} ({dims}, {len(blob):,}바이트)")
        return 0
    except RawPreviewError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
