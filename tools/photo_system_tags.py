#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🏷️ 정형 시스템 태그 레지스트리 (photo_system_tags.py)

대시보드가 시스템 차원에서 붙이고 관리하는 정형 태그 10종의 이름·별칭·정규화 규칙을 한곳에 모읍니다.

1. 파일손상         (key: damaged)         — photos.error 에 실제 오류가 있는 사진과 자동 동기화
                                             (source='system'). 수동으로 켜고 끌 수도 있습니다.
2. AI생성           (key: ai_generated)    — AI 로 만든 이미지·동영상. 'ai생성' · 'AI 생성' 등은 같은 태그로 모읍니다.
3. 인물라벨링금지   (key: no_face_label)   — 이 사진은 얼굴·인물 라벨링 대상에서 뺍니다 (사진 단위).
                                             예전 이름 '라벨링금지' 는 별칭으로 계속 호환합니다.
4. 주민번호         (key: rrn)             — 사진 속 글자(OCR)·AI 설명에서 한국 주민등록번호 형식이 감지된 사진
                                             (source='system'). contains_korean_rrn() 은 bool 만 돌려주며
                                             번호 원문은 저장·출력하지 않습니다.
5. 날짜미상         (key: date_uncertain)  — 촬영일(EXIF)이 없어 파일명·폴더명·수정 시각으로 날짜를 추정해 채운 사진·동영상
                                             (source='system', photo_flags.note 의 '[추정 날짜]'). 예전에 직접 붙이던
                                             그대로의 이름이고, '날짜미정확' · '날짜추정' · '추정 날짜' 는 같은 태그로 모읍니다.
6. 바코드           (key: barcode)         — OpenCV BarcodeDetector · zxing-cpp 보조 디코더로 실제 1D 바코드가 디코드된 사진
                                             (source='system'). 디코드된 값·상품번호 같은 원문은 저장하지 않고 검출 여부만 남깁니다.
7. QR               (key: qr)              — OpenCV QRCodeDetector · zxing-cpp 보조 디코더로 실제 QR(2D) 이 디코드된 사진
                                             (source='system'). QR 안의 URL·토큰 같은 원문은 저장하지 않고 검출 여부만 남깁니다.
8. 쿠폰             (key: coupon)          — 사진 속 글자(text_in_image)의 보수적 쿠폰 문구 판정, 또는 실제 바코드·QR 검출 +
                                             쿠폰성 문구 조합 (source='system'). 일반 영수증·간판은 피하도록 조합 규칙을 씁니다.
9. 카톡사진         (key: kakaotalk)       — 파일 이름(basename)이 카카오톡 저장 형식(KakaoTalk_… · kakaotalk_… 또는
                                             13자리 유닉스 ms 타임스탬프 이름)인 사진·동영상 (source='system').
10. 키즈노트        (key: kidsnote)        — 파일 이름에 키즈노트 사진 주소(kids-i.kakaocdn.net · up-kids-kage.kakao.com)가
                                             들어간 사진 (source='system').

- 사람이 직접 입력한 태그(대시보드 설명·태그 저장, 일괄 태그, API)는 normalize_tag 를 거쳐
  정형 태그는 위 정식 이름으로, 나머지 태그는 예전처럼 소문자·공백 정리 형태로 저장됩니다.
- AI 가 붙인 태그 '손상'(사물이 손상된 사진일 수 있음)은 '파일손상' 과 합치지 않습니다.
  TAG_ALIASES 에도 '손상' 을 넣지 않으며, 백필도 '손상' 행은 건드리지 않습니다.
- 이 모듈은 photo_index.py · photo_faces.py · photo_ai.py 가 import 하므로 다른 모듈을 import 하지 않습니다.
  (OpenCV·zxing-cpp·Pillow·numpy 는 detect_codes_in_image() 안에서만 필요할 때 가져오며,
  zxing-cpp 가 설치돼 있지 않으면 조용히 OpenCV 단독으로 동작합니다.)
"""

import argparse
import calendar
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone

TAG_MAX = 40
TAG_DAMAGED = "파일손상"
TAG_AI_GENERATED = "AI생성"
TAG_NO_FACE_LABEL = "인물라벨링금지"
TAG_RRN = "주민번호"
TAG_DATE_UNCERTAIN = "날짜미상"
TAG_BARCODE = "바코드"
TAG_QR = "QR"
TAG_COUPON = "쿠폰"
TAG_KAKAOTALK = "카톡사진"
TAG_KIDSNOTE = "키즈노트"

# 화면·API·필터가 공유하는 정식 이름 (key → 정식 태그)
CANONICAL_SYSTEM_TAGS = {
    "damaged": TAG_DAMAGED,
    "ai_generated": TAG_AI_GENERATED,
    "no_face_label": TAG_NO_FACE_LABEL,
    "rrn": TAG_RRN,
    "date_uncertain": TAG_DATE_UNCERTAIN,
    "barcode": TAG_BARCODE,
    "qr": TAG_QR,
    "coupon": TAG_COUPON,
    "kakaotalk": TAG_KAKAOTALK,
    "kidsnote": TAG_KIDSNOTE,
}
SYSTEM_TAGS = tuple(CANONICAL_SYSTEM_TAGS.values())
SYSTEM_TAG_KEYS = tuple(CANONICAL_SYSTEM_TAGS.keys())
TAG_KEY_BY_NAME = {name: key for key, name in CANONICAL_SYSTEM_TAGS.items()}

# 별칭 → 정식 이름. 키는 공백을 무시하고 소문자로 비교합니다 (_squash).
TAG_ALIASES = {
    "ai생성": TAG_AI_GENERATED,
    "AI 생성": TAG_AI_GENERATED,
    "ai 생성": TAG_AI_GENERATED,
    "라벨링금지": TAG_NO_FACE_LABEL,
    "인물 라벨링 금지": TAG_NO_FACE_LABEL,
    "얼굴라벨링금지": TAG_NO_FACE_LABEL,
    "파일 손상": TAG_DAMAGED,
    "주민등록번호": TAG_RRN,
    "날짜미정확": TAG_DATE_UNCERTAIN,
    "날짜 미정확": TAG_DATE_UNCERTAIN,
    "날짜 부정확": TAG_DATE_UNCERTAIN,
    "날짜부정확": TAG_DATE_UNCERTAIN,
    "날짜추정": TAG_DATE_UNCERTAIN,
    "날짜 추정": TAG_DATE_UNCERTAIN,
    "추정 날짜": TAG_DATE_UNCERTAIN,
    "추정날짜": TAG_DATE_UNCERTAIN,
    "날짜 미상": TAG_DATE_UNCERTAIN,
    "qr코드": TAG_QR,
    "qr 코드": TAG_QR,
    "큐알": TAG_QR,
    "큐알코드": TAG_QR,
    "큐알 코드": TAG_QR,
    "bar code": TAG_BARCODE,
    "카톡 사진": TAG_KAKAOTALK,
    "카카오톡사진": TAG_KAKAOTALK,
    "카카오톡 사진": TAG_KAKAOTALK,
    "키즈 노트": TAG_KIDSNOTE,
}

# 손상 tag(사물 손상 사진)는 정형 태그가 아닙니다 — 절대 합치지 않습니다.
UNTOUCHED_SIMILAR_TAG = "손상"

# 자동 태그의 출처
DAMAGED_SOURCE = "system"
RRN_SOURCE = "system"
DATE_UNCERTAIN_SOURCE = "system"
BARCODE_SOURCE = "system"
QR_SOURCE = "system"
COUPON_SOURCE = "system"
KAKAOTALK_SOURCE = "system"
KIDSNOTE_SOURCE = "system"
CODE_SCAN_VERSION = 2   # 검출 규칙·전처리가 바뀌면 올려서 기존 캐시를 다시 검사할 수 있게 합니다.
                        # 2: zxing-cpp 보조 디코더 추가 (1: OpenCV BarcodeDetector·QRCodeDetector 단독)


def _squash(text):
    return "".join(str(text or "").split()).lower()


_CANONICAL_BY_SQUASH = {}
for _canon in SYSTEM_TAGS:
    _CANONICAL_BY_SQUASH[_squash(_canon)] = _canon
for _alias, _canon in TAG_ALIASES.items():
    _CANONICAL_BY_SQUASH[_squash(_alias)] = _canon


def clean_tag(raw):
    """기존 대시보드 태그 저장 규칙: 앞 #·앞뒤 공백 제거, 공백 하나로, 소문자, 40자 제한."""
    return " ".join(str(raw or "").strip().lstrip("#").split()).lower()[:TAG_MAX]


def normalize_tag(raw):
    """수동·API 태그를 저장 모양으로 다듬습니다.
    정형 시스템 태그와 그 별칭은 정식 이름(예: 'AI생성' · '인물라벨링금지' · '파일손상')으로,
    나머지는 예전처럼 소문자 정리 형태로 돌려줍니다."""
    base = clean_tag(raw)
    return _CANONICAL_BY_SQUASH.get(_squash(base), base)


def is_system_tag(tag):
    """이 태그(별칭 포함)가 정형 시스템 태그인지."""
    return normalize_tag(tag) in SYSTEM_TAGS


def system_tag_key(tag):
    """정식 이름(또는 별칭) → key('damaged' | 'ai_generated' | 'no_face_label'), 아니면 None."""
    return TAG_KEY_BY_NAME.get(normalize_tag(tag))


def tag_variants(tag):
    """같은 뜻으로 DB 에 저장돼 있을 수 있는 태그 표기들(정식 이름 + 별칭의 저장형)."""
    canon = normalize_tag(tag)
    if canon not in SYSTEM_TAGS:
        return (clean_tag(tag),)
    out = [canon]
    for alias, c in TAG_ALIASES.items():
        if c == canon:
            v = clean_tag(alias)
            if v and v not in out:
                out.append(v)
    low = canon.lower()
    if low not in out:
        out.append(low)
    return tuple(out)


def tag_variants_lower(tag):
    """대소문자 구분 없이 비교할 때(필터 SQL) 쓰는 소문자 변형 목록."""
    return tuple(sorted({v.lower() for v in tag_variants(tag) if v}))


def sql_in_list(values):
    """SQL IN (...) 안에 넣을 따옴표 목록 (우리 상수만 들어옵니다)."""
    return ", ".join("'" + str(v).replace("'", "''") + "'" for v in values)


def no_label_tag_variants():
    """'인물라벨링금지' 로 취급해야 하는 저장 표기들 (canonical + legacy '라벨링금지' 별칭)."""
    return tag_variants(TAG_NO_FACE_LABEL)


def no_label_tag_in_sql():
    """photo_tags.tag IN (...) 에 그대로 넣는 목록 문자열."""
    return sql_in_list(no_label_tag_variants())


def ensure_schema(conn):
    """photo_tags 테이블이 없으면 만듭니다 (photo_index 가 이미 만들지만 독립 실행에도 안전)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS photo_tags ("
        " sha256 TEXT NOT NULL, tag TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'ai',"
        " PRIMARY KEY (sha256, tag))")


def tag_rows_for_photo(conn, sha256):
    """이 사진의 (tag, source) 목록."""
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT tag, source FROM photo_tags WHERE sha256 = ? ORDER BY rowid", (sha256,))]


def tag_state_for_photo(conn, sha256):
    """정형 시스템 태그 10종의 이 사진 상태 — 화면의 원클릭 토글 칩에 그대로 씁니다.
    돌려줌: [{"key", "tag", "on", "source"}, ...] (정식 이름 순서)."""
    found = {}
    for tag, source in tag_rows_for_photo(conn, sha256):
        canon = normalize_tag(tag)
        if canon not in SYSTEM_TAGS:
            continue
        prev = found.get(canon)
        # 사람이 붙인 표시(user)를 가장 우선, 그다음 system, 그다음 ai
        rank = {"user": 3, "system": 2, "ai": 1}.get(source or "", 0)
        if prev is None or rank > prev[1]:
            found[canon] = (source or "ai", rank)
    out = []
    for key in SYSTEM_TAG_KEYS:
        canon = CANONICAL_SYSTEM_TAGS[key]
        hit = found.get(canon)
        out.append({"key": key, "tag": canon, "on": hit is not None,
                    "source": hit[0] if hit else None})
    return out


def photo_has_system_tag(conn, sha256, tag):
    """이 사진에 정형 태그(별칭 포함)가 붙어 있나."""
    variants = tag_variants(tag)
    if not variants:
        return False
    marks = ",".join("?" * len(variants))
    return conn.execute(
        f"SELECT 1 FROM photo_tags WHERE sha256 = ? AND tag IN ({marks}) LIMIT 1",
        (sha256, *variants)).fetchone() is not None


def set_system_tag(conn, sha256, tag, enabled, source=None):
    """정형 태그 하나를 켜고 끕니다 (커밋은 부르는 쪽이 합니다).
    - 켬: 정식 이름으로 저장(별칭 행이 남아 있으면 흡수해 정리). 기본 source 는 파일손상 'user'(수동 표시),
      나머지 'user'. (자동 파일손상 동기화는 sync_damaged_tag 가 source='system' 으로 따로 넣습니다.)
    - 끔: 정식 이름·별칭 행을 모두 지웁니다 (source 무관).
    돌려줌: {"changed": bool, "on": enabled, "tag": canon}."""
    canon = normalize_tag(tag)
    if canon not in SYSTEM_TAGS:
        raise ValueError(f"정형 시스템 태그가 아닙니다: {tag}")
    variants = tag_variants(canon)
    if enabled:
        src = source or "user"
        changed = False
        if not photo_has_system_tag(conn, sha256, canon):
            changed = True
        # 별칭(예: 라벨링금지) 행은 정식 이름으로 흡수합니다
        legacy = [v for v in variants if v != canon]
        legacy_marks = ",".join("?" * len(legacy))
        if legacy:
            conn.execute(
                f"DELETE FROM photo_tags WHERE sha256 = ? AND tag IN ({legacy_marks})",
                (sha256, *legacy))
        conn.execute(
            "INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?) "
            "ON CONFLICT(sha256, tag) DO UPDATE SET source = excluded.source",
            (sha256, canon, src))
        return {"changed": True if legacy else changed, "on": True, "tag": canon}
    marks = ",".join("?" * len(variants))
    removed = conn.execute(
        f"DELETE FROM photo_tags WHERE sha256 = ? AND tag IN ({marks})",
        (sha256, *variants)).rowcount
    return {"changed": bool(removed), "on": False, "tag": canon}


# ---------------------------------------------------------------- 🇰🇷 주민등록번호 판별 (bool 만 반환 · 원문 미저장)

# 앞 6자리(YYMMDD) + 선택 구분자('-', 공백, 없음) + 뒤 7자리(성별코드 1자리 + 6자리), 앞뒤에 다른 숫자가 붙으면 제외
_RRN_CANDIDATE_RE = re.compile(r"(?<!\d)(\d{6})(?:-| )?(\d)(\d{6})(?!\d)")
# 체크섬이 안 맞아도 형식만으로 감지해도 되는 명시 라벨 (후보 번호 근처에 있을 때만)
_RRN_LABEL_RE = re.compile(
    r"(?:주민\s*등록\s*번호|주민\s*번호|resident\s+registration\s+number|\bRRN\b)", re.IGNORECASE)
_RRN_LABEL_BEFORE = 30    # 라벨을 찾아볼 후보 앞 글자 수
_RRN_LABEL_AFTER = 12     # 라벨을 찾아볼 후보 뒤 글자 수
_RRN_WEIGHTS = (2, 3, 4, 5, 6, 7, 8, 9, 2, 3, 4, 5)


def _rrn_century(gender):
    """성별코드(7번째 자리) → 출생 연도 세기. 지원하지 않으면 None.
    1·2=내국인 1900년대, 3·4=내국인 2000년대, 9·0=1800년대, 5·6=외국인 1900년대, 7·8=외국인 2000년대."""
    if gender in ("1", "2"):
        return 1900
    if gender in ("3", "4"):
        return 2000
    if gender in ("9", "0"):
        return 1800
    if gender in ("5", "6"):
        return 1900
    if gender in ("7", "8"):
        return 2000
    return None


def _rrn_valid_birth(digits13):
    """앞 6자리가 성별코드로 유효한 YYMMDD 날짜인지 (월 1~12, 달력에 있는 날짜·윤년 포함)."""
    century = _rrn_century(digits13[6])
    if century is None:
        return False
    yy, mm, dd = int(digits13[0:2]), int(digits13[2:4]), int(digits13[4:6])
    if not 1 <= mm <= 12:
        return False
    year = century + yy
    try:
        days_in_month = calendar.monthrange(year, mm)[1]
    except ValueError:
        return False
    return 1 <= dd <= days_in_month


def _rrn_checksum_ok(digits13):
    """주민등록번호 13자리 검증 체크섬 (가중치 2~9,2~5 · mod 11).
    2020년 10월 이후 발급분은 임의번호라 체크섬이 안 맞을 수 있습니다."""
    total = sum(int(d) * w for d, w in zip(digits13[:12], _RRN_WEIGHTS))
    return int(digits13[12]) == (11 - (total % 11)) % 10


def contains_korean_rrn(text):
    """텍스트에 한국 주민등록번호가 있는지만 bool 로 돌려줍니다.

    - 앞 6자리가 성별코드로 유효한 YYMMDD 날짜이고, 뒤 7자리가 성별코드 + 6자리인 13자리만 봅니다.
      (구분자 '-'·공백·없음 모두)
    - 앞뒤가 다른 숫자에 붙어 있으면 보지 않습니다 ((?<!\\d)…(?!\\d)) — 14자리 숫자·바코드 조각 제외.
    - 13자리 검증 체크섬이 맞으면 감지합니다.
    - 체크섬이 안 맞아도 근처에 '주민등록번호'·'주민번호'·'RRN' 라벨이 있으면 형식+날짜 일치만으로 감지합니다.
    - 번호 원문은 저장·출력하지 않고 오직 True/False 만 돌려줍니다."""
    if not isinstance(text, str) or not text:
        return False
    for m in _RRN_CANDIDATE_RE.finditer(text):
        digits13 = m.group(1) + m.group(2) + m.group(3)
        if not _rrn_valid_birth(digits13):
            continue
        if _rrn_checksum_ok(digits13):
            return True
        start, end = m.span()
        window = text[max(0, start - _RRN_LABEL_BEFORE): min(len(text), end + _RRN_LABEL_AFTER)]
        if _RRN_LABEL_RE.search(window):
            return True
    return False


def tag_rrn_if_found(conn, sha256, *texts, commit=False):
    """texts 중 하나라도 한국 주민등록번호가 보이면 '주민번호'(source='system') 태그를 붙입니다.
    번호 원문은 어디에도 저장하지 않으며, 돌려줌: {"tagged": bool, "added": bool}.
    - 이미 'user'(사람이 직접 켠 표시)가 있으면 그대로 두고, 'ai' 로만 있으면 'system' 으로 올립니다."""
    if not any(contains_korean_rrn(t) for t in texts):
        return {"tagged": False, "added": False}
    ensure_schema(conn)
    existing = conn.execute(
        "SELECT source FROM photo_tags WHERE sha256 = ? AND tag = ?", (sha256, TAG_RRN)).fetchone()
    added = False
    if existing is None:
        conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                     (sha256, TAG_RRN, RRN_SOURCE))
        added = True
    elif existing[0] not in ("user", RRN_SOURCE):
        conn.execute("UPDATE photo_tags SET source = ? WHERE sha256 = ? AND tag = ?",
                     (RRN_SOURCE, sha256, TAG_RRN))
    if commit:
        conn.commit()
    return {"tagged": True, "added": added}


def tag_date_uncertain(conn, sha256, *, commit=False):
    """촬영일을 추정해 채운 사진·동영상에 '날짜미상'(source='system') 태그를 붙입니다 (멱등).
    - 이미 '날짜미상' 이 'user'(사람이 직접 붙임)로 있으면 그대로 둡니다.
    - 'ai' 로만 있거나 '날짜미정확'·'날짜추정' 같은 별칭 행이 있으면 정식 이름 하나로 모읍니다.
    돌려줌: {"tagged": True, "added": bool} (added=True 는 새로 붙인 경우)."""
    ensure_schema(conn)
    variants = tag_variants(TAG_DATE_UNCERTAIN)
    marks = ",".join("?" * len(variants))
    rows = conn.execute(
        f"SELECT tag, source FROM photo_tags WHERE sha256 = ? AND tag IN ({marks})",
        (sha256, *variants)).fetchall()
    if not rows:
        conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                     (sha256, TAG_DATE_UNCERTAIN, DATE_UNCERTAIN_SOURCE))
        added = True
    else:
        added = False
        keep_source = "user" if any((s or "") == "user" for _, s in rows) else DATE_UNCERTAIN_SOURCE
        canon_source = next((s for t, s in rows if t == TAG_DATE_UNCERTAIN), None)
        if len(rows) > 1 or canon_source is None:
            # 별칭 행은 정식 이름 하나로 흡수
            conn.execute(f"DELETE FROM photo_tags WHERE sha256 = ? AND tag IN ({marks})",
                         (sha256, *variants))
            conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                         (sha256, TAG_DATE_UNCERTAIN, keep_source))
        elif canon_source != keep_source:
            conn.execute("UPDATE photo_tags SET source = ? WHERE sha256 = ? AND tag = ?",
                         (keep_source, sha256, TAG_DATE_UNCERTAIN))
    if commit:
        conn.commit()
    return {"tagged": True, "added": added}


# ---------------------------------------------------------------- 🏷️ 바코드 · QR · 쿠폰 자동 태그

# 쿠폰 문구 판정 — 일반 영수증·메뉴판·간판을 피하기 위해 '혼자서도 쿠폰인 말'과 '같이 있을 때만 쿠폰인 말'을 나눕니다.
_COUPON_STRONG = (
    "기프티콘", "모바일쿠폰", "무료쿠폰", "할인권", "금액권", "교환권", "교환처", "쿠폰",
)
_COUPON_PERIOD = ("유효기간", "사용기간", "유효기한", "사용기한")
_COUPON_COMPANION = (
    "바코드", "교환", "할인", "증정", "무료", "쿠폰", "금액권", "상품권", "할인권", "교환권",
)
_COUPON_CODE_TEXT = (
    "쿠폰", "교환", "할인", "유효기간", "사용기간", "유효기한", "사용기한", "금액권", "상품권",
    "기프티콘", "무료", "증정", "할인권", "교환권",
)


def coupon_text_match(text_in_image, *, has_barcode=False, has_qr=False):
    """사진 속 글자(text_in_image)와 실제 코드 검출 여부로 쿠폰 사진인지 보수적으로 판정합니다.

    - 강한 쿠폰 문구(기프티콘·모바일쿠폰·무료쿠폰·할인권·금액권·교환권·교환처·쿠폰)가 하나라도 있으면 True.
    - 유효기간·사용기간 등 기간 문구 + 바코드·교환·할인·증정·무료·쿠폰·상품권 같은 단서,
      또는 실제 바코드·QR 검출 + 쿠폰성 문구가 함께 있을 때만 True.
    - 단순 '할인'·'유효기간'·'상품권' 하나, 일반 영수증·카드 잔액 화면·간판·교환기 같은 문구만으로는 False.
    """
    text = str(text_in_image or "").strip()
    if not text:
        return False
    if any(word in text for word in _COUPON_STRONG):
        return True
    period = any(word in text for word in _COUPON_PERIOD)
    if period and (has_barcode or has_qr or any(word in text for word in _COUPON_COMPANION)):
        return True
    if (has_barcode or has_qr) and any(word in text for word in _COUPON_CODE_TEXT):
        return True
    return False


def ensure_code_scan_table(conn):
    """OpenCV 검출 캐시 표 photo_code_scan 을 만듭니다. 검출 여부만 저장하고 디코드 원문은 저장하지 않습니다."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS photo_code_scan ("
        " sha256 TEXT PRIMARY KEY,"
        " version INTEGER NOT NULL DEFAULT 1,"
        " status TEXT NOT NULL DEFAULT 'ok',"
        " barcode INTEGER NOT NULL DEFAULT 0,"
        " qr INTEGER NOT NULL DEFAULT 0,"
        " error TEXT,"
        " checked_at TEXT NOT NULL,"
        " elapsed_ms INTEGER)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_photo_code_scan_version "
                 "ON photo_code_scan(version, status)")


def save_code_scan_result(conn, sha256, barcode, qr, *, status="ok", error=None,
                          elapsed_ms=None, version=CODE_SCAN_VERSION, commit=False):
    """검출 결과(불리언)를 캐시에 저장합니다. 디코드된 문자열은 인자로도 받지 않습니다."""
    ensure_code_scan_table(conn)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO photo_code_scan (sha256, version, status, barcode, qr, error, checked_at, elapsed_ms) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(sha256) DO UPDATE SET version = excluded.version, status = excluded.status, "
        " barcode = excluded.barcode, qr = excluded.qr, error = excluded.error, "
        " checked_at = excluded.checked_at, elapsed_ms = excluded.elapsed_ms",
        (sha256, int(version), str(status or "ok"), int(bool(barcode)), int(bool(qr)),
         (str(error)[:300] if error else None), now,
         (int(elapsed_ms) if elapsed_ms is not None else None)))
    if commit:
        conn.commit()


def _tag_auto_system(conn, sha256, tag, *, source="system", commit=False):
    """자동 판정으로 정형 태그를 붙입니다 (멱등).
    - 이미 source='user' 로 표시돼 있으면 유지(kept_user=True).
    - 같은 태그가 'ai' 로만 있으면 자동 판정 출처(source='system')로 올립니다(upgraded=True).
    돌려줌: {"tagged": True, "added": bool, "upgraded": bool, "kept_user": bool}."""
    ensure_schema(conn)
    canon = normalize_tag(tag)
    existing = conn.execute(
        "SELECT source FROM photo_tags WHERE sha256 = ? AND tag = ?", (sha256, canon)).fetchone()
    added = upgraded = kept_user = False
    if existing is None:
        conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                     (sha256, canon, source))
        added = True
    elif (existing[0] or "") == "user":
        kept_user = True
    elif (existing[0] or "") != source:
        conn.execute("UPDATE photo_tags SET source = ? WHERE sha256 = ? AND tag = ?",
                     (source, sha256, canon))
        upgraded = True
    if commit:
        conn.commit()
    return {"tagged": True, "added": added, "upgraded": upgraded, "kept_user": kept_user}


def tag_visual_codes_for_sha(conn, sha256, has_barcode, has_qr, text_in_image=None, *, commit=False):
    """OpenCV 검출 결과와 사진 속 글자로 '바코드'·'QR'·'쿠폰' 자동 태그를 붙입니다 (멱등).
    실제로 디코드된 바코드·QR 이 있을 때만 각 태그를 붙이고, 쿠폰은 coupon_text_match 규칙으로 판정합니다.
    돌려줌: {"barcode": {...}, "qr": {...}, "coupon": {...}} (붙일 근거가 없으면 tagged=False).
    """
    empty = {"tagged": False, "added": False, "upgraded": False, "kept_user": False}
    out = {"barcode": dict(empty), "qr": dict(empty), "coupon": dict(empty)}
    if has_barcode:
        out["barcode"] = _tag_auto_system(conn, sha256, TAG_BARCODE, source=BARCODE_SOURCE)
    if has_qr:
        out["qr"] = _tag_auto_system(conn, sha256, TAG_QR, source=QR_SOURCE)
    if coupon_text_match(text_in_image, has_barcode=has_barcode, has_qr=has_qr):
        out["coupon"] = _tag_auto_system(conn, sha256, TAG_COUPON, source=COUPON_SOURCE)
    if commit:
        conn.commit()
    return out


def tag_coupon_if_found(conn, sha256, text_in_image, *, has_barcode=False, has_qr=False, commit=False):
    """글자(과 필요하면 코드 검출 여부)로 쿠폰 문구가 확인되면 '쿠폰'(source='system') 태그를 붙입니다."""
    if not coupon_text_match(text_in_image, has_barcode=has_barcode, has_qr=has_qr):
        return {"tagged": False, "added": False, "upgraded": False, "kept_user": False}
    return _tag_auto_system(conn, sha256, TAG_COUPON, source=COUPON_SOURCE, commit=commit)


def tag_coupon_from_photo_ai(conn, sha256, text_in_image, *, commit=False):
    """photo_ai 저장 시 쿠폰 태그를 판정합니다. 바코드·QR 검출 캐시가 있으면 그 결과도 함께 씁니다."""
    ensure_code_scan_table(conn)
    row = conn.execute(
        "SELECT barcode, qr FROM photo_code_scan WHERE sha256 = ? AND version = ? AND status = 'ok'",
        (sha256, CODE_SCAN_VERSION)).fetchone()
    has_barcode = bool(row[0]) if row else False
    has_qr = bool(row[1]) if row else False
    return tag_coupon_if_found(conn, sha256, text_in_image, has_barcode=has_barcode, has_qr=has_qr,
                               commit=commit)


# ---------------------------------------------------------------- 💬 카톡사진 · 🧒 키즈노트 자동 태그 (파일 이름)

# 카카오톡이 저장하는 이름 — KakaoTalk_20160425_104122847.jpg · KakaoTalk_Video_....mp4 · kakaotalk_1404707634212.png
_KAKAOTALK_NAME_RE = re.compile(r"^kakaotalk[_-]", re.IGNORECASE)
# 구버전 안드로이드 카톡 등 메신저가 붙인 13자리 유닉스 ms 타임스탬프 이름 — 1434865622435.jpeg · 1434328352030-1.jpg
_UNIX_TIMESTAMP_NAME_RE = re.compile(
    r"^\d{13}(?:-\d+)?\.(?:jpe?g|png|webp|gif|bmp|mp4|mov|3gp)$", re.IGNORECASE)
# 키즈노트가 내려 주는 사진 주소가 파일 이름에 그대로 남은 경우
_KIDSNOTE_HOSTS = ("kids-i.kakaocdn.net", "up-kids-kage.kakao.com")


def _filename_base(name):
    return str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()


def filename_system_tag(name):
    """파일 이름(경로의 마지막 조각)만으로 알 수 있는 정형 태그 — '카톡사진' · '키즈노트', 아니면 None.
    - 카카오톡 저장 이름: KakaoTalk_… / kakaotalk_… · 13자리 유닉스 ms 타임스탬프 이름(1434865622435.jpeg 등)
    - 키즈노트 사진 주소(kids-i.kakaocdn.net · up-kids-kage.kakao.com)가 든 이름
    - 일반 날짜 이름(20150925_100138.jpg · Snow_2021-01-01.jpg 등)은 해당하지 않습니다."""
    base = _filename_base(name)
    if not base:
        return None
    if _KAKAOTALK_NAME_RE.match(base) or _UNIX_TIMESTAMP_NAME_RE.match(base):
        return TAG_KAKAOTALK
    if any(host in base for host in _KIDSNOTE_HOSTS):
        return TAG_KIDSNOTE
    return None


def tag_filename_system_tag(conn, sha256, name, *, commit=False):
    """파일 이름이 카톡사진·키즈노트 형식이면 해당 정형 태그(source='system')를 붙입니다 (멱등).
    - 이미 source='user' 로 표시돼 있으면 그대로 둡니다. 'ai' 로만 있으면 'system' 으로 올립니다.
    돌려줌: {"tagged": bool, "tag": str|None, "added": bool, "upgraded": bool, "kept_user": bool}."""
    tag = filename_system_tag(name)
    out = {"tagged": False, "tag": None, "added": False, "upgraded": False, "kept_user": False}
    if not tag:
        return out
    source = KAKAOTALK_SOURCE if tag == TAG_KAKAOTALK else KIDSNOTE_SOURCE
    res = _tag_auto_system(conn, sha256, tag, source=source)
    out.update(tag=tag, **res)
    if commit:
        conn.commit()
    return out


def _decoded_any(value):
    """OpenCV decode 결과(str·tuple·list·None)에 비어 있지 않은 문자열이 있는지."""
    if value is None:
        return False
    if isinstance(value, (str, bytes)):
        try:
            return bool(value.decode("utf-8", "ignore").strip()) if isinstance(value, bytes) else bool(value.strip())
        except Exception:
            return False
    try:
        return any(_decoded_any(v) for v in value)
    except TypeError:
        return bool(str(value).strip())


# ---------------------------------------------------------------- zxing-cpp 보조 디코더
# OpenCV BarcodeDetector 는 Code 128 회원증 바코드를 배율에 따라 놓치는 경우가 있어
# zxing-cpp 를 보조 디코더로 함께 씁니다. zxing-cpp 가 없으면 조용히 건너뜁니다.
# 어느 경우에도 디코드된 원문(번호·URL)은 반환·저장·로그하지 않고 형식 분류(bool)만 씁니다.
_ZXING_LINEAR_FORMATS = frozenset({
    "Code128", "Code39", "Code39Std", "Code39Ext", "Code32", "Code93", "Codabar",
    "ITF", "ITF14", "DataBar", "DataBarOmni", "DataBarStk", "DataBarStkOmni", "DataBarLtd",
    "DataBarExp", "DataBarExpStk", "DataBarExpanded", "DataBarLimited",
    "EAN13", "EAN8", "EAN5", "EAN2", "EANUPC", "ISBN", "UPCA", "UPCE", "PZN",
    "Telepen", "TelepenAlpha", "TelepenNumeric", "DXFilmEdge",
})
_ZXING_QR_FORMATS = frozenset({"QRCode", "QRCodeModel1", "QRCodeModel2", "MicroQRCode", "RMQRCode"})
_ZXING_OTHER_2D_FORMATS = frozenset({
    "DataMatrix", "Aztec", "AztecCode", "AztecRune", "PDF417", "CompactPDF417",
    "MicroPDF417", "MaxiCode",
})


def _zxing_load():
    """zxing-cpp 모듈을 돌려줍니다. 설치돼 있지 않으면 None (OpenCV 단독으로 계속 동작)."""
    try:
        import zxingcpp
    except Exception:
        return None
    return zxingcpp


def _zxing_format_kind(fmt):
    """zxing-cpp 형식 → 'barcode'(1D 선형) · 'qr'(QR 계열·기타 2D 매트릭스) · None(알 수 없음).
    형식 이름만 보며 디코드된 원문은 보지 않습니다."""
    name = ""
    if fmt is not None:
        name = str(getattr(fmt, "name", "") or "").strip()
        if not name or name.isdigit():
            name = str(fmt).rsplit(".", 1)[-1].strip()
    if not name:
        return None
    if name in _ZXING_LINEAR_FORMATS:
        return "barcode"
    if name in _ZXING_QR_FORMATS or name in _ZXING_OTHER_2D_FORMATS:
        return "qr"
    low = name.lower()
    if not low or low == "none":
        return None
    if "qr" in low or any(k in low for k in ("datamatrix", "aztec", "pdf417", "maxicode")):
        return "qr"
    return None


def _zxing_detect(image):
    """zxing-cpp 보조 디코더로 실제 바코드·QR 이 디코드되는지만 bool 로 돌려줍니다 (원문 미보관).
    돌려줌: (barcode: bool, qr: bool). zxing-cpp 가 없거나 읽지 못하면 (False, False)."""
    zx = _zxing_load()
    if zx is None:
        return False, False
    try:
        found = zx.read_barcodes(image)
    except Exception:
        return False, False
    barcode = qr = False
    for item in found or ():
        try:
            if not getattr(item, "valid", True):
                continue
            payload = str(getattr(item, "text", "") or "").strip()
            raw = getattr(item, "bytes", b"") or b""
            if not payload and not raw:
                continue
            kind = _zxing_format_kind(getattr(item, "format", None))
        except Exception:
            continue
        if kind == "barcode":
            barcode = True
        elif kind == "qr":
            qr = True
        if barcode and qr:
            break
    return barcode, qr


def _barcode_decoded(detector, image):
    """BarcodeDetector 로 실제 바코드가 디코드됐는지만 bool 로 돌려줍니다 (원문 미보관)."""
    try:
        r = detector.detectAndDecode(image)
        if r and _decoded_any(r[0]):
            return True
    except Exception:
        pass
    try:
        r2 = detector.detectAndDecodeMulti(image)
        if r2 and isinstance(r2[0], bool):
            return bool(r2[0]) and len(r2) > 1 and _decoded_any(r2[1])
        return bool(r2) and _decoded_any(r2[0])
    except Exception:
        return False


def _qr_decoded(detector, image):
    """QRCodeDetector 로 실제 QR 이 디코드됐는지만 bool 로 돌려줍니다 (원문 미보관)."""
    try:
        r = detector.detectAndDecode(image)
        if r and _decoded_any(r[0]):
            return True
    except Exception:
        pass
    try:
        r2 = detector.detectAndDecodeMulti(image)
        if r2 and isinstance(r2[0], bool):
            return bool(r2[0]) and len(r2) > 1 and _decoded_any(r2[1])
        return bool(r2) and _decoded_any(r2[0])
    except Exception:
        return False


def detect_codes_in_image(path, *, max_dim=1600):
    """사진 한 장에서 바코드·QR 코드가 실제로 디코드되는지 검사합니다.

    - 우선 zxing-cpp 보조 디코더(있으면)로 검사하고, 아직 못 찾은 종류만 OpenCV BarcodeDetector·
      QRCodeDetector 로 채웁니다 (zxing-cpp 미설치 환경은 기존처럼 OpenCV 단독).
    - 큰 사진은 max_dim(기본 1600px)으로 줄여서 CPU·메모리 사용을 줄입니다. EXIF 회전(orientation≠1)만 보정합니다.
    - 디코드에 성공한 사실만 돌려주며, 디코드된 값·URL·번호 원문은 반환하거나 로그에 남기지 않습니다.
    - 돌려줌: {"ok": bool, "barcode": bool, "qr": bool, "error": str|None, "elapsed_ms": int}.
    """
    t0 = time.time()
    result = {"ok": False, "barcode": False, "qr": False, "error": None, "elapsed_ms": 0}
    try:
        import cv2
        import numpy as np
        from PIL import Image, ImageOps
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except Exception:
            pass
        with Image.open(path) as im:
            if max(im.size) > max_dim:
                try:
                    im.draft("RGB", (max_dim, max_dim))
                except Exception:
                    pass
            try:
                orient = im.getexif().get(0x0112, 1)
            except Exception:
                orient = 1
            if orient not in (None, 1):
                im = ImageOps.exif_transpose(im)
            if max(im.size) > max_dim:
                im.thumbnail((max_dim, max_dim))
            rgb = im.convert("RGB")
            image = np.asarray(rgb)[:, :, ::-1].copy()
        h, w = image.shape[:2]
        if w < 64 or h < 64 or w * h < 10000:
            result["ok"] = True
            result["elapsed_ms"] = int((time.time() - t0) * 1000)
            return result
        # zxing-cpp 보조 디코더 먼저 — 찾은 종류는 OpenCV 를 다시 돌리지 않습니다.
        zx_barcode, zx_qr = _zxing_detect(rgb)
        result["barcode"] = bool(zx_barcode)
        result["qr"] = bool(zx_qr)
        errors = []
        if not result["barcode"]:
            try:
                bd = cv2.barcode.BarcodeDetector()
                result["barcode"] = bool(_barcode_decoded(bd, image))
            except Exception as exc:
                errors.append(f"barcode: {type(exc).__name__}: {exc}")
        if not result["qr"]:
            try:
                qr = cv2.QRCodeDetector()
                result["qr"] = bool(_qr_decoded(qr, image))
            except Exception as exc:
                errors.append(f"qr: {type(exc).__name__}: {exc}")
        result["ok"] = not errors
        if errors:
            result["error"] = "; ".join(errors)[:300]
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:300]
    result["elapsed_ms"] = int((time.time() - t0) * 1000)
    return result


def backfill_coupon_text(conn, *, dry_run=False, commit=True, manifest_path=None):
    """기존 photo_ai.text_in_image 글에서 보수적 쿠폰 문구를 찾아 '쿠폰'(source='system') 태그를 붙입니다.
    이미지 디코드 없이 DB 조회만 하므로 빠르고, 글 본문은 반환·manifest 저장하지 않습니다.
    돌려줌: {dry_run, scanned, matched, newly_tagged, already_tagged, upgraded, kept_user, photo_ids}."""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT sha256, text_in_image FROM photo_ai "
        "WHERE text_in_image IS NOT NULL AND TRIM(text_in_image) != '' ORDER BY sha256").fetchall()
    stats = {"dry_run": bool(dry_run), "scanned": len(rows), "matched": 0,
             "newly_tagged": 0, "already_tagged": 0, "upgraded": 0, "kept_user": 0,
             "photo_ids": []}
    conn.execute("SAVEPOINT backfill_coupon_text")
    try:
        for sha, text in rows:
            if not coupon_text_match(text):
                continue
            stats["matched"] += 1
            res = _tag_auto_system(conn, sha, TAG_COUPON, source=COUPON_SOURCE)
            if res["added"]:
                stats["newly_tagged"] += 1
            else:
                stats["already_tagged"] += 1
            if res["upgraded"]:
                stats["upgraded"] += 1
            if res["kept_user"]:
                stats["kept_user"] += 1
            stats["photo_ids"].extend(int(r[0]) for r in conn.execute(
                "SELECT id FROM photos WHERE sha256 = ? ORDER BY id", (sha,)))
        stats["photo_ids"].sort()
        if dry_run:
            conn.execute("ROLLBACK TO backfill_coupon_text")
            conn.execute("RELEASE backfill_coupon_text")
        else:
            conn.execute("RELEASE backfill_coupon_text")
            if commit:
                conn.commit()
    except Exception:
        try:
            conn.execute("ROLLBACK TO backfill_coupon_text")
            conn.execute("RELEASE backfill_coupon_text")
        except sqlite3.Error:
            pass
        raise
    if manifest_path:
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(stats, fh, ensure_ascii=False, indent=2)
    return stats


def sync_damaged_tag(conn, photo_id, *, commit=False):
    """photos.error 상태에 맞춰 '파일손상'(source='system') 태그를 자동으로 붙이거나 뗍니다.
    - photos.error 가 비어 있지 않으면 '파일손상'(source='system') 을 넣습니다 (이미 있으면 그대로).
    - 오류가 없어지면 자동으로 붙였던 source='system' 행만 지웁니다.
      사람이 직접 붙인 '파일손상'(source='user' 등)은 건드리지 않습니다.
    돌려줌: {"photo_id", "sha256", "on", "added", "removed"} 또는 사진이 없으면 None."""
    row = conn.execute("SELECT sha256, error FROM photos WHERE id = ?", (photo_id,)).fetchone()
    if row is None:
        return None
    sha, err = row[0], row[1]
    has_error = bool((err or "").strip())
    canon = TAG_DAMAGED
    added = 0
    removed = 0
    if has_error:
        cur = conn.execute(
            "INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
            (sha, canon, DAMAGED_SOURCE))
        added = int(cur.rowcount or 0)
    else:
        cur = conn.execute(
            "DELETE FROM photo_tags WHERE sha256 = ? AND tag = ? AND source = ?",
            (sha, canon, DAMAGED_SOURCE))
        removed = int(cur.rowcount or 0)
    if commit:
        conn.commit()
    return {"photo_id": int(photo_id), "sha256": sha, "on": has_error,
            "added": added, "removed": removed}


def _before_counts(conn):
    tag_counts = {}
    for tag, source, count in conn.execute(
            "SELECT tag, source, COUNT(*) FROM photo_tags GROUP BY tag, source"):
        tag_counts[f"{tag}|{source}"] = int(count)
    errors = conn.execute(
        "SELECT COUNT(*) FROM photos WHERE TRIM(COALESCE(error, ''), ' ' || char(9) || char(13) || char(10)) != ''"
    ).fetchone()[0]
    return {"tag_counts": tag_counts, "error_photos": int(errors or 0)}


def backfill(conn, *, dry_run=False, commit=True, manifest_path=None):
    """운영 DB 백필 (멱등 · 되돌리기 쉬움):
    1) 별칭으로 저장된 정형 태그를 정식 이름으로 병합 (이미 정식 이름 행이 있으면 source 를 합칩니다:
       user 가 하나라도 있으면 user, 아니면 기존 source 유지).
    2) photos.error 가 있는 사진에 '파일손상'(source='system') 부여.
    3) '손상' 태그는 건드리지 않으며 전후 건수가 같은지 확인합니다.

    돌려줌: 통계 dict (manifest_path 가 있으면 JSON 으로도 저장)."""
    ensure_schema(conn)
    before = _before_counts(conn)
    stats = {
        "dry_run": bool(dry_run),
        "before": {"error_photos": before["error_photos"],
                   "system_related_tags": {k: v for k, v in before["tag_counts"].items()
                                           if k.split("|", 1)[0] in set(SYSTEM_TAGS) | set(TAG_ALIASES)
                                           or k.startswith(UNTOUCHED_SIMILAR_TAG + "|")}},
        "migrated": {},        # "from→to": count
        "merged_conflicts": 0, # 정식 행이 이미 있어 source 만 합친 건수
        "damaged_added": 0,
        "rows": [],            # 자세한 처리 내역 (최대 5000줄)
    }
    conn.execute("SAVEPOINT backfill_system_tags")
    try:
        # 1) 별칭 → 정식 이름
        for canon in SYSTEM_TAGS:
            for variant in tag_variants(canon):
                if variant == canon:
                    continue
                rows = conn.execute(
                    "SELECT sha256, source FROM photo_tags WHERE tag = ? ORDER BY sha256",
                    (variant,)).fetchall()
                for sha, source in rows:
                    existing = conn.execute(
                        "SELECT source FROM photo_tags WHERE sha256 = ? AND tag = ?",
                        (sha, canon)).fetchone()
                    if existing is None:
                        conn.execute(
                            "INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                            (sha, canon, source or "user"))
                        merged = False
                    else:
                        merged = True
                        stats["merged_conflicts"] += 1
                        # 사람이 붙인 흔적(user)이 한쪽에라도 있으면 user 로 남깁니다
                        new_source = existing[0]
                        if (source or "") == "user" and new_source != "user":
                            new_source = "user"
                        if new_source != existing[0]:
                            conn.execute(
                                "UPDATE photo_tags SET source = ? WHERE sha256 = ? AND tag = ?",
                                (new_source, sha, canon))
                    conn.execute("DELETE FROM photo_tags WHERE sha256 = ? AND tag = ?", (sha, variant))
                    key = f"{variant}→{canon}"
                    stats["migrated"][key] = stats["migrated"].get(key, 0) + 1
                    if len(stats["rows"]) < 5000:
                        stats["rows"].append({"action": "migrate", "from": variant, "to": canon,
                                              "sha256": sha, "source": source, "merged": merged})
        # 2) photos.error → 파일손상 (source='system')
        err_rows = conn.execute(
            "SELECT id, sha256 FROM photos WHERE TRIM(COALESCE(error, ''), ' ' || char(9) || char(13) || char(10)) != '' "
            "ORDER BY id").fetchall()
        for pid, sha in err_rows:
            cur = conn.execute(
                "INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                (sha, TAG_DAMAGED, DAMAGED_SOURCE))
            if cur.rowcount:
                stats["damaged_added"] += 1
                if len(stats["rows"]) < 5000:
                    stats["rows"].append({"action": "damaged_tag", "photo_id": int(pid),
                                          "sha256": sha, "tag": TAG_DAMAGED, "source": DAMAGED_SOURCE})
        after = _before_counts(conn)
        unchanged = (before["tag_counts"].get(f"{UNTOUCHED_SIMILAR_TAG}|ai"),) == \
                    (after["tag_counts"].get(f"{UNTOUCHED_SIMILAR_TAG}|ai"),)
        suspicious_before = {k: v for k, v in before["tag_counts"].items()
                             if k.startswith(UNTOUCHED_SIMILAR_TAG + "|")}
        suspicious_after = {k: v for k, v in after["tag_counts"].items()
                            if k.startswith(UNTOUCHED_SIMILAR_TAG + "|")}
        stats["untouched_similar_tag"] = {
            "tag": UNTOUCHED_SIMILAR_TAG, "before": suspicious_before, "after": suspicious_after,
            "unchanged": suspicious_before == suspicious_after}
        if not unchanged or suspicious_before != suspicious_after:
            raise RuntimeError("'손상' 태그가 백필 도중 바뀌었습니다 — 중단합니다")
        stats["after"] = {"error_photos": after["error_photos"],
                          "system_related_tags": {k: v for k, v in after["tag_counts"].items()
                                                  if k.split("|", 1)[0] in set(SYSTEM_TAGS) | set(TAG_ALIASES)
                                                  or k.startswith(UNTOUCHED_SIMILAR_TAG + "|")}}
        if dry_run:
            conn.execute("ROLLBACK TO backfill_system_tags")
            conn.execute("RELEASE backfill_system_tags")
        else:
            conn.execute("RELEASE backfill_system_tags")
            if commit:
                conn.commit()
    except Exception:
        try:
            conn.execute("ROLLBACK TO backfill_system_tags")
            conn.execute("RELEASE backfill_system_tags")
        except sqlite3.Error:
            pass
        raise
    if manifest_path:
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(stats, fh, ensure_ascii=False, indent=2)
    return stats


def backfill_rrn(conn, *, dry_run=False, commit=True, manifest_path=None):
    """기존 AI 분석 글(photo_ai.text_in_image · caption)에서 한국 주민등록번호를 찾아
    '주민번호'(source='system') 태그를 부여합니다.

    번호 원문·글 본문은 저장하거나 반환하지 않고 건수와 photo_id 만 돌려줍니다 (manifest 도 같습니다).
    돌려줌: {dry_run, scanned, matched, newly_tagged, already_tagged, by_field{text_in_image, caption}, photo_ids}."""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT sha256, text_in_image, caption FROM photo_ai "
        "WHERE (text_in_image IS NOT NULL AND TRIM(text_in_image) != '') "
        "   OR (caption IS NOT NULL AND TRIM(caption) != '') ORDER BY sha256").fetchall()
    stats = {"dry_run": bool(dry_run), "scanned": len(rows), "matched": 0,
             "newly_tagged": 0, "already_tagged": 0,
             "by_field": {"text_in_image": 0, "caption": 0}, "photo_ids": []}
    conn.execute("SAVEPOINT backfill_rrn")
    try:
        for sha, text_in_image, caption in rows:
            hit_text = contains_korean_rrn(text_in_image)
            hit_caption = contains_korean_rrn(caption)
            if not (hit_text or hit_caption):
                continue
            stats["matched"] += 1
            if hit_text:
                stats["by_field"]["text_in_image"] += 1
            if hit_caption:
                stats["by_field"]["caption"] += 1
            res = tag_rrn_if_found(conn, sha, text_in_image, caption)
            if res["added"]:
                stats["newly_tagged"] += 1
            else:
                stats["already_tagged"] += 1
            pids = [int(r[0]) for r in conn.execute(
                "SELECT id FROM photos WHERE sha256 = ? ORDER BY id", (sha,))]
            stats["photo_ids"].extend(pids)
        stats["photo_ids"].sort()
        if dry_run:
            conn.execute("ROLLBACK TO backfill_rrn")
            conn.execute("RELEASE backfill_rrn")
        else:
            conn.execute("RELEASE backfill_rrn")
            if commit:
                conn.commit()
    except Exception:
        try:
            conn.execute("ROLLBACK TO backfill_rrn")
            conn.execute("RELEASE backfill_rrn")
        except sqlite3.Error:
            pass
        raise
    if manifest_path:
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(stats, fh, ensure_ascii=False, indent=2)
    return stats


def backfill_date_uncertain(conn, *, dry_run=False, commit=True, manifest_path=None):
    """photo_flags.note 에 '[추정 날짜]' 가 적힌 사진·동영상에 '날짜미상'(source='system') 태그를 부여합니다.
    (파일명·폴더명·수정 시각으로 날짜를 추정해 taken_at 을 채운 기존 기록과 한 가지 이름으로 통일)

    멱등 — 이미 '날짜미상'(user 포함)이 있으면 그대로 둡니다.
    돌려줌: {dry_run, matched, newly_tagged, already_tagged, kept_user, photo_ids, sha256s}."""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT p.id, p.sha256 FROM photo_flags f JOIN photos p ON p.sha256 = f.sha256 "
        "WHERE f.note LIKE '%[추정 날짜]%' ORDER BY p.id").fetchall()
    stats = {"dry_run": bool(dry_run), "matched": len(rows), "newly_tagged": 0,
             "already_tagged": 0, "kept_user": 0, "photo_ids": [], "sha256s": []}
    conn.execute("SAVEPOINT backfill_date_uncertain")
    try:
        for pid, sha in rows:
            before = conn.execute(
                "SELECT source FROM photo_tags WHERE sha256 = ? AND tag = ?",
                (sha, TAG_DATE_UNCERTAIN)).fetchone()
            res = tag_date_uncertain(conn, sha)
            if res["added"]:
                stats["newly_tagged"] += 1
            else:
                stats["already_tagged"] += 1
                if before is not None and before[0] == "user":
                    stats["kept_user"] += 1
            stats["photo_ids"].append(int(pid))
            stats["sha256s"].append(sha)
        if dry_run:
            conn.execute("ROLLBACK TO backfill_date_uncertain")
            conn.execute("RELEASE backfill_date_uncertain")
        else:
            conn.execute("RELEASE backfill_date_uncertain")
            if commit:
                conn.commit()
    except Exception:
        try:
            conn.execute("ROLLBACK TO backfill_date_uncertain")
            conn.execute("RELEASE backfill_date_uncertain")
        except sqlite3.Error:
            pass
        raise
    if manifest_path:
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(stats, fh, ensure_ascii=False, indent=2)
    return stats


def backfill_filename_system_tags(conn, *, dry_run=False, commit=True, manifest_path=None):
    """기존 사진의 파일 이름에서 '카톡사진'·'키즈노트'(source='system') 태그를 붙입니다.

    - 실제로 있는 파일(photo_files.missing = 0)의 이름만 봅니다. 한 사진(sha256)에 파일이 여럿이면
      하나라도 맞으면 붙입니다.
    - 사람이 직접 붙인 source='user' 태그는 그대로 둡니다. 'ai' 로만 있으면 'system' 으로 올립니다.
    - 멱등. 돌려줌: {dry_run, scanned_files, matched_photos, newly_tagged, already_tagged, upgraded,
      kept_user, by_tag: {태그: {matched, newly_tagged, already_tagged, upgraded, kept_user, photo_ids}}}."""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT p.id, p.sha256, f.rel_path, f.file_name "
        "FROM photo_files f JOIN photos p ON p.id = f.photo_id "
        "WHERE COALESCE(f.missing, 0) = 0 ORDER BY p.id, f.id").fetchall()
    matches = {}   # sha256 -> {photo_id, tags}
    for photo_id, sha, rel_path, file_name in rows:
        name = file_name or str(rel_path or "").rsplit("/", 1)[-1]
        tag = filename_system_tag(name)
        if not tag:
            continue
        entry = matches.setdefault(sha, {"photo_id": int(photo_id), "tags": []})
        if tag not in entry["tags"]:
            entry["tags"].append(tag)
    empty_counts = lambda: {"matched": 0, "newly_tagged": 0, "already_tagged": 0,
                            "upgraded": 0, "kept_user": 0, "photo_ids": []}
    by_tag = {TAG_KAKAOTALK: empty_counts(), TAG_KIDSNOTE: empty_counts()}
    stats = {"dry_run": bool(dry_run), "scanned_files": len(rows), "matched_photos": len(matches),
             "newly_tagged": 0, "already_tagged": 0, "upgraded": 0, "kept_user": 0,
             "by_tag": by_tag}
    conn.execute("SAVEPOINT backfill_filename_system_tags")
    try:
        for sha, entry in matches.items():
            pid = entry["photo_id"]
            for tag in entry["tags"]:
                b = by_tag[tag]
                b["matched"] += 1
                b["photo_ids"].append(pid)
                source = KAKAOTALK_SOURCE if tag == TAG_KAKAOTALK else KIDSNOTE_SOURCE
                res = _tag_auto_system(conn, sha, tag, source=source)
                if res["added"]:
                    stats["newly_tagged"] += 1
                    b["newly_tagged"] += 1
                else:
                    stats["already_tagged"] += 1
                    b["already_tagged"] += 1
                if res["upgraded"]:
                    stats["upgraded"] += 1
                    b["upgraded"] += 1
                if res["kept_user"]:
                    stats["kept_user"] += 1
                    b["kept_user"] += 1
        for b in by_tag.values():
            b["photo_ids"].sort()
        if dry_run:
            conn.execute("ROLLBACK TO backfill_filename_system_tags")
            conn.execute("RELEASE backfill_filename_system_tags")
        else:
            conn.execute("RELEASE backfill_filename_system_tags")
            if commit:
                conn.commit()
    except Exception:
        try:
            conn.execute("ROLLBACK TO backfill_filename_system_tags")
            conn.execute("RELEASE backfill_filename_system_tags")
        except sqlite3.Error:
            pass
        raise
    if manifest_path:
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(stats, fh, ensure_ascii=False, indent=2)
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description="정형 시스템 태그(파일손상·AI생성·인물라벨링금지·주민번호·날짜미상·바코드·QR·쿠폰·카톡사진·키즈노트) 백필 도구")
    ap.add_argument("command", choices=["backfill", "show", "backfill-rrn", "backfill-date-uncertain",
                                       "backfill-coupon-text", "backfill-filename-tags"],
                    help="backfill: 정형 태그 병합·파일손상 부여, show: 지금 집계만, backfill-rrn: AI 글에서 주민번호 태그 부여, "
                         "backfill-date-uncertain: '[추정 날짜]' 기록 사진·동영상에 날짜미상 태그 부여, "
                         "backfill-coupon-text: text_in_image 쿠폰 문구로 쿠폰 태그 부여, "
                         "backfill-filename-tags: 파일 이름으로 카톡사진·키즈노트 태그 부여")
    ap.add_argument("--db", required=True, help="photo_index.db 경로")
    ap.add_argument("--dry-run", action="store_true", help="변경 없이 결과만 확인")
    ap.add_argument("--manifest", help="처리 내역 JSON 저장 경로")
    args = ap.parse_args(argv)
    conn = sqlite3.connect(args.db, timeout=60)
    try:
        conn.execute("PRAGMA busy_timeout = 60000")
        if args.command == "show":
            print(json.dumps(_before_counts(conn), ensure_ascii=False, indent=2))
            show_tags = tuple(SYSTEM_TAGS) + ("ai생성", "라벨링금지", UNTOUCHED_SIMILAR_TAG)
            marks = ", ".join("?" * len(show_tags))
            for row in conn.execute(
                    f"SELECT tag, source, COUNT(*) FROM photo_tags WHERE tag IN ({marks}) "
                    "GROUP BY tag, source ORDER BY tag, source", show_tags):
                print(f"  {row[0]} | {row[1]} | {row[2]}")
            return 0
        if args.command == "backfill-filename-tags":
            stats = backfill_filename_system_tags(conn, dry_run=args.dry_run, commit=not args.dry_run,
                                                  manifest_path=args.manifest)
            print(json.dumps(stats, ensure_ascii=False, indent=2))
            if not args.dry_run:
                print("quick_check:", conn.execute("PRAGMA quick_check").fetchone()[0])
            return 0
        if args.command == "backfill-rrn":
            stats = backfill_rrn(conn, dry_run=args.dry_run, commit=not args.dry_run,
                                 manifest_path=args.manifest)
            print(json.dumps(stats, ensure_ascii=False, indent=2))
            if not args.dry_run:
                print("quick_check:", conn.execute("PRAGMA quick_check").fetchone()[0])
            return 0
        if args.command == "backfill-date-uncertain":
            stats = backfill_date_uncertain(conn, dry_run=args.dry_run, commit=not args.dry_run,
                                            manifest_path=args.manifest)
            print(json.dumps(stats, ensure_ascii=False, indent=2))
            if not args.dry_run:
                print("quick_check:", conn.execute("PRAGMA quick_check").fetchone()[0])
            return 0
        if args.command == "backfill-coupon-text":
            stats = backfill_coupon_text(conn, dry_run=args.dry_run, commit=not args.dry_run,
                                         manifest_path=args.manifest)
            print(json.dumps(stats, ensure_ascii=False, indent=2))
            if not args.dry_run:
                print("quick_check:", conn.execute("PRAGMA quick_check").fetchone()[0])
            return 0
        stats = backfill(conn, dry_run=args.dry_run, commit=not args.dry_run, manifest_path=args.manifest)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        if not args.dry_run:
            print("quick_check:", conn.execute("PRAGMA quick_check").fetchone()[0])
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
