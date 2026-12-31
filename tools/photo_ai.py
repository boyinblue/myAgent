#!/usr/bin/env python3
"""사진 DB(photo_index.db)의 이미지를 LLM Dashboard 의 비전 모델로 분석해 설명과 키워드를 기록합니다.

- 결과는 photo_ai(설명·사진 속 글자)와 photo_tags(키워드 레이블)에 사진 내용(sha256) 기준으로 저장합니다.
- LLM Dashboard: OpenAI 호환 /v1/chat/completions 에 이미지를 base64 로 보냅니다.
  주소는 config.json 의 photo_ai.base_url(없으면 환경 변수 PHOTO_AI_BASE_URL), 모델은 photo_ai.model,
  토큰은 .env 의 LLM_DASHBOARD_TOKEN.
- 모델은 LLM Dashboard 관리자가 미리 올려 두어야 합니다 (안 올라가 있으면 409).
- 대시보드에서 사진 한 장을 골라 Gemini(GEMINI_API_KEY)에게 물어볼 수도 있습니다. 이때만 사진이 Google 로 나갑니다.
- 이미 분석한 사진은 건너뛰므로 중간에 멈춰도 다시 실행하면 이어서 합니다.
- config.json 의 photo_ai.skip_sensitive 가 true(기본)면 민감 사진(photo_flags.sensitive)은 건너뜁니다.
- AI 분석은 민감 표시를 붙이기만 합니다 (나체로 보이면 sensitive = 1). 민감 표시를 1 → 0 으로 자동으로 풀지
  않습니다 — 사람이 안 찍힌 민감 사진은 대시보드 🛠 사진 관리 → 🛡️ 민감 사진 검토에 추천만 하고,
  관리자가 명시적으로 승인한 사진만 풉니다.
- 사람 사진 판정: 모델의 has_person·people·category 뿐 아니라 키워드(사람 관련 낱말)와 설명(caption)까지
  함께 보아 사람이 조금이라도 보이면 사람 사진으로 봅니다 (민감 해제 추천에서 뺍니다).
- AI 로 만든 이미지·동영상이면 키워드에 'AI생성' 이 붙습니다 (EXIF Software·XMP 에 ComfyUI·Stable Diffusion
  같은 도구 이름이 남아 있으면 모델이 빠뜨려도 반드시 붙입니다).
- AI 가 민감 표시를 붙인 일은 자동 처리 기록(photo_auto_log, logs/photo_auto.log)에 남습니다.
- 병렬 분석(analyze concurrency, 기본 2 · config.json photo_ai.concurrency · --concurrency):
  로컬 LLM Dashboard 일 때만 기본 2 로 Pi 이미지 준비와 원격 요청을 프리페치(ThreadPoolExecutor)합니다.
  Gemini 는 rate limit 에 민감해 항상 1(직렬)입니다. SQLite 쓰기·stats·person_ids 는 메인 스레드에서만 합니다.
  concurrency=1 이면 예전처럼 한 장씩 직렬로 처리합니다.

사용법:
    python tools/photo_ai.py models                      # LLM Dashboard 모델 목록과 상태
    python tools/photo_ai.py analyze [--limit N] [--model M] [--type image|video] [--retry-errors] [--redo] [--rehint] [--concurrency 2]
    (실패한 사진은 하루 뒤 analyze 때 다시 시도합니다. --retry-errors 는 바로 다시)
    python tools/photo_ai.py one <photo_id>              # 사진 하나 분석해 결과 출력 (시험용)
    python tools/photo_ai.py stats                       # 분석 진행 상황
    python tools/photo_ai.py retag                       # 키워드 규칙을 바꾼 뒤 저장된 결과에 다시 적용 (모델 호출 없음)
    python tools/photo_ai.py tags [--limit 50]           # 많이 붙은 키워드
    python tools/photo_ai.py unmark-non-people [--dry-run | --apply]   # 비인물 민감 해제 미리보기(기본) · --apply 로 실행
    python tools/photo_ai.py restore-auto-unmarked [--dry-run | --apply]  # 예전에 자동 해제된 민감 사진 다시 잠그기

다른 도구(tools/post_hide_ai.py 등)는 ask_text(cfg, prompt, engine='gemini'|'local')로 글만 있는 프롬프트를 보냅니다.
"""

import argparse
import base64
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import photo_index as pix  # noqa: E402
import photo_system_tags as pst  # noqa: E402  정형 시스템 태그(파일손상·AI생성·인물라벨링금지·주민번호·날짜미상·바코드·QR·쿠폰)
import staff_hold  # noqa: E402  사무실 일시 정지·퇴근
import disk_detach  # noqa: E402  💾 디스크 안전 분리 — drain 중에는 새 분석을 시작하지 않음
import wol  # noqa: E402  PC Wake-on-LAN (config.json llm_wol)
import llm_health  # noqa: E402  LLM 서버 마지막 성공·끊김 기록

# ⚠️ ImageFile.LOAD_TRUNCATED_IMAGES 전역 설정은 건드리지 않습니다 (기본 False 유지 — 손상 감지 보존).
#    잘린 사진 썸네일 복구는 photo_index.make_thumbnail 이 잠깐 허용하는 폴백만 씁니다.

AI_LOCK = pix.PROJECT_ROOT / ".runtime" / "photo_ai.lock"
AI_LOG = pix.PROJECT_ROOT / "logs" / "photo_ai.log"
AI_CURRENT = pix.PROJECT_ROOT / ".runtime" / "photo_ai_current"   # 지금 분석 중인 사진 id (대시보드 사무실 화면용)
RETRY_ERRORS_AFTER_DAYS = 1   # 실패한 사진을 다시 시도하기까지
FACE_AUTO_SCAN_ENV = "DASHBOARD_FACE_AUTO_SCAN"      # "0" 이면 Pixel → Face 자동 출근 끄기 (대시보드 faces.py 와 같은 이름)
FACE_AUTO_HANDOFF_PATH = "/internal/faces/auto-scan"  # 대시보드 내부 전용 Face 자동 출근 요청 경로
DASHBOARD_LOCAL_URL_ENV = "MYAGENT_DASHBOARD_URL"
DEFAULT_DASHBOARD_URL = "http://127.0.0.1:5000"
FACE_AUTO_HANDOFF_TIMEOUT = 3.0
DEFAULTS = {
    "base_url": "",        # 비우면 config.json photo_ai.base_url → 환경 변수 PHOTO_AI_BASE_URL (예: http://<llm-dashboard-host>:8770/v1)
    "model": "",            # 비우면 올라가 있는 비전 모델 중 첫 번째
    "max_side": 1024,       # 모델에 보낼 이미지의 긴 변(px)
    "timeout": 180,
    "max_tags": 12,
    "skip_sensitive": True,
    "use_hints": True,      # 폴더·파일 이름, 사람이 쓴 설명을 참고 정보로 함께 보냄
    "gemini_models": ["gemini-3.8-flash", "gemini-flash-lite-latest"],   # 대시보드의 '제미나이에게 물어보기'. 앞에서부터 시도
    "gemini_max_side": 1536,   # 간판·지형지물로 위치를 알아볼 수 있게 조금 크게
    "concurrency": None,    # 동시에 분석할 사진 수 — 비우면 자동 (로컬 LLM Dashboard 2, Gemini 1)
}
DEFAULT_CONCURRENCY = 2     # 로컬 LLM Dashboard 일 때 기본 동시 분석 수 (1 = 예전처럼 한 장씩)
GEMINI_CONCURRENCY = 1      # Gemini 는 rate limit 에 민감해 항상 한 장씩
MAX_CONCURRENCY = 8         # Pi·PC 가 감당할 수 있는 상한
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_COMMENT_LEN = 1000
GEMINI = "gemini"   # analyze_photo 의 model 에 넣으면 Gemini 에 물어봅니다
_EMPTY_LOCATION = {"", "없음", "모름", "알 수 없음", "빈 문자열", "불명", "n/a", "none", "null", "unknown"}
MAX_TAG_LEN = 20
STOP_AFTER_CONSECUTIVE_FAILURES = 5

SYSTEM_PROMPT = ("너는 사진을 보고 내용을 한국어로 정리하는 도우미다. 게임 화면·스크린캡처(특히 Pokémon GO·포켓몬고)면 그 게임을 알아보고 "
                 "태그에 게임 이름(예: '포켓몬고')을 넣는다. 반드시 JSON 객체 하나만 출력한다.")

# 날짜 페이지 '그날의 요약(AI)' — 사진 설명·태그·시각·위치를 모은 기록으로 하루를 요약합니다
DAY_SUMMARY_SYSTEM_PROMPT = (
    "너는 가족의 사진 기록을 정리해 주는 다정한 기록가다. "
    "주어진 사진 기록만 근거로 그날 하루를 한국어 2~4문장으로 자연스럽고 따뜻하게 요약한다. "
    "기록에 없는 사실은 지어내지 않는다. 인사말·제목·목록·따옴표 없이 요약 문장만 출력한다."
)
DAY_SUMMARY_MAX_LEN = 1200
# 키워드를 항목별로 받아 같은 개념이 늘 같은 단어로 붙게 합니다 (사진 종류·사람은 정해진 단어 중에서만).
# 계절은 모델이 자주 지어내고 촬영일(taken_at)로 알 수 있어 묻지 않습니다.
# '사물'·'기타'는 모델이 고를 수 있게만 두고 키워드로는 붙이지 않습니다 (TAG_STOPWORDS).
CATEGORIES = ["인물", "풍경", "음식", "동물", "사물", "문서", "스크린샷", "행사", "기타"]
PEOPLE = ["아기", "아이", "어른", "노인", "가족", "단체"]
# 사람이 찍힌 사진으로 보는 키워드. 사진 종류 '인물'·증명사진·people + 흔히 쓰는 사람 관련 낱말
# (가족·친구·커플·결혼·직업·신체 부위 등). 민감 해제 추천에서 사람 사진을 빼는 데 씁니다
# (TAG_SYNONYMS 로 같은 뜻을 합친 대표 단어도 함께 들어 있습니다).
PERSON_TAGS = frozenset([
    "인물", "증명사진", "여권사진", "신분증사진", "반명함", "초상", "프로필", "셀카", "인물사진", "단체사진",
    *PEOPLE,
    "아이들", "아기", "어린이", "유아", "신생아", "자녀", "아들", "딸", "딸아이", "아들아이",
    "엄마", "아빠", "부모님", "아내", "남편", "와이프", "형", "누나", "언니", "오빠", "동생",
    "할머니", "할아버지", "조부모", "삼촌", "이모", "고모", "사촌", "조카", "친정", "시댁", "장인", "장모",
    "커플", "연인", "친구", "친구들", "동료", "신부", "신랑", "신랑신부", "결혼", "결혼식", "웨딩", "하객",
    "육아", "모임", "회식", "사람", "사람들", "군중", "손님", "관객", "관광객", "여행객", "행인",
    "남자", "여자", "남성", "여성", "청년", "소년", "소녀", "아가씨", "총각", "학생", "군인", "선수",
])
# 사진 설명(caption)·원본 응답(raw JSON)에서 사람을 가리키는 낱말을 찾을 때 쓰는 규칙
# (아이스크림·아이폰·딸기·형광등 같은 사물 낱말은 걸리지 않게 막습니다).
_CAPTION_PERSON_NEG = re.compile(
    r"(?:사람|인물|얼굴|아무도|인기척)(?:들)?(?:이|은|도|가|을|를)?\s*"
    r"(?:(?:한\s*(?:명|사람)|하나)\s*도?|전혀|단\s*한\s*명도|조금도)?\s*"
    r"(?:없|안\s*보|보이지\s*않|찾아볼\s*수\s*없|나오지\s*않|등장하지\s*않|볼\s*수\s*없)")
_CAPTION_PERSON_RE = re.compile(
    r"(?:남자|여자|남성|여성|어린이|유아|신생아|가족|친구|동료|연인|커플|신부|신랑|군인|학생|어른|노인|"
    r"할머니|할아버지|엄마|아빠|아내|남편|아들|셀카|인물|단체|사람|얼굴|초상|증명사진|여권사진|신분증사진|반명함|부모님|와이프|"
    r"누나|언니|동생|오빠|손님|군중|웨딩|결혼식|육아|모임|회식|청년|소년|소녀|아가씨|총각|관광객|여행객|행인|"
    r"강사|선생님|의사|간호사|직원|뒷모습|옆모습|프로필|아이들|사람들|"
    r"아이(?!스크림|폰|패드|돌|템)|아기(?!자기)|딸(?!기)|"
    r"웃고\s*있|웃는\s*(?:모습|얼굴|사람)|미소\s*(?:짓|를\s*짓|면)|"
    r"서\s*있|앉아\s*있|안고\s*있|손을\s*잡|포즈|카메라를\s*보|바라보고\s*있|걸어가고\s*있|걸어오고\s*있|"
    r"\b(?:man|men|woman|women|people|person|persons|family|child|children|kid|kids|baby|girl|boy|selfie|couple|portrait|bride|groom|soldier|student|friends?)\b)")
USER_PROMPT = """이 사진을 보고 아래 JSON 형식으로만 답해줘. 설명이나 코드블록 없이 JSON만 출력해.
{
  "caption": "사진 내용을 한국어 1~3문장으로 구체적으로 설명",
  "category": "사진 종류 하나: %(categories)s",
  "has_person": "사진 속에 사람(얼굴, 뒷모습, 옆모습, 단체, 멀리 있는 사람, 거울·액자·사진 속 인물 포함)이 한 명이라도 보이면 true, 사람이 전혀 없으면 false",
  "people": ["사진 속 사람. %(people)s 중에서 해당하는 것만 (사람이 없으면 빈 배열)"],
  "place": "장소 한 단어 (예: 바다, 해변, 산, 숲, 공원, 놀이터, 집, 식당, 카페, 학교, 도시, 거리, 차 안 / 모르겠으면 빈 문자열)",
  "activity": "활동·행사 한 단어 (예: 식사, 여행, 생일, 놀이, 그림그리기, 등산, 수영, 캠핑, 운동, 공연, 졸업식 / 없으면 빈 문자열)",
  "tags": ["사진을 다시 찾을 때 떠올릴 만한 핵심 대상 2~5개"],
  "text": "사진 속에 보이는 글자 (없으면 빈 문자열)",
  "sensitive": "나체·알몸(목욕·탈의·성기·가슴 등 신체 노출)이 보이면 true, 평범한 옷차림이나 일상 사진이면 false"
}

사람(has_person·people) 규칙:
- 화면에 사람이 한 명이라도 보이면 has_person 을 true 로 답해. 얼굴이 작게 보이거나, 뒷모습·옆모습·몸의 일부만 보이거나, 멀리 배경에 있는 사람, 거울·액자·사진 속에 비친 사람도 포함해.
- 사람이 보이면 category 가 풍경·음식·행사 등이어도 has_person 은 true 로 하고, people 에 해당하는 말(아이·어른·가족·단체 등)을 넣고 tags 에도 '인물' 또는 해당하는 사람 키워드를 넣어.
- 사람이 전혀 없을 때만 has_person 을 false 로 하고 people 은 빈 배열로 둬.

tags 규칙:
- 이 사진만의 특징이 되는 대상을 한국어 명사 한두 단어로 (예: 케이크, 강아지, 레고, 자전거, 눈사람, 바베큐, 단풍, 기차)
- 탁자·의자·바닥·벽·창문·손·옷·조명 같은 어느 사진에나 있는 것, 색깔, 분위기·감정(미소, 행복 등), '사진'·'모습' 같은 말은 쓰지 말 것
- category·people·place·activity 에 이미 쓴 단어는 다시 쓰지 말 것
- 증명사진·여권사진·신분증사진처럼 한 사람의 얼굴이 정면으로 화면에 크게 클로즈업되어 있으면 tags 에 반드시 '증명사진' 을 포함할 것
- AI로 생성·합성한 이미지나 동영상(AI 특유의 질감·구도·문자 왜곡·메타데이터·워터마크 등으로 AI 생성물로 보이면) tags 에 반드시 'AI생성' 을 포함할 것
- 게임 화면·스크린캡처면 어떤 게임인지 알아보고 게임 이름을 tags 에 넣을 것. 특히 Pokémon GO(포켓몬고) 스크린캡처·게임 화면이면 tags 에 반드시 '포켓몬고' 를 포함할 것

sensitive 규칙:
- 사진에 나체·알몸이 보이면 true 로 답해 (목욕·탈의·수영장·침실에서 옷을 벗은 모습, 성기·가슴·엉덩이 같은 신체 노출이 보이는 경우).
- 평범한 옷차림이나 일상 사진이면 false. 얼굴·팔·다리·어깨처럼 흔히 보이는 피부만으로는 true 로 하지 마.
- 나체인지 확실하지 않으면 false 로 두고, 분명히 보일 때만 true 로 답해."""


HINT_PROMPT = """

참고 정보 (사진을 보관한 폴더·파일 이름과 사람이 남긴 메모. 틀리거나 다른 사진 이야기일 수 있음):
%(hints)s
- 사진에 보이는 내용과 맞을 때만 caption·tags 에 반영해 (예: 폴더 이름의 여행지·행사 이름, 메모 속 장소·사람 관계).
- "AI 생성 도구 흔적" 이 있으면 화면에 안 보여도 AI 로 만든 파일이니, tags 에 'AI생성' 을 넣고 caption 에도 AI 로 만든 이미지·영상임을 밝혀.
- 사진에 보이지 않는 내용을 지어내지 말고, 맞지 않으면 무시해."""


LOCATION_PROMPT = """

위 JSON 에 "location" 항목을 하나 더 넣어줘: 사진을 찍은 곳의 실제 지명 (예: "제주 서귀포시 성산일출봉").
- 간판·건물·지형, GPS 좌표, 참고 정보, 사용자 의견을 근거로 알 수 있는 데까지만 적어 (예: 시·군까지만 알면 거기까지).
- 짐작이면 끝에 "(추정)" 을 붙이고, 근거가 없으면 빈 문자열로 둬. "집"·"식당" 같은 일반 장소는 location 이 아니라 place 에 적어."""

COMMENT_PROMPT = """

이 사진은 전에 분석한 적이 있고, 사용자가 아래 의견을 줬어.
%(previous)s사용자 의견: %(comment)s
- 사용자는 이 사진을 직접 아는 사람이니, 사진만 보고 한 짐작이나 이전 결과와 다르면 의견을 따라.
- 의견을 반영해서 모든 항목을 처음부터 다시 작성해. caption 에 "사용자 의견에 따르면" 같은 말은 쓰지 마."""

VIDEO_COLLAGE_PROMPT = """

이 이미지는 동영상의 초반(20%)·중반(50%)·후반(80%) 3개 장면을 이어 붙인 콜라주다. 세 장면을 모두 살펴 동영상 전체의 흐름과 주요 장면을 설명해."""


def build_prompt(hints=None, comment=None, previous=None, want_location=False, video_collage=False):
    """previous: 의견과 함께 보여줄 이전 분석 결과 (photo_ai_info 형식).
    video_collage=True 면 입력 이미지가 동영상 3개 장면(20%·50%·80%) 콜라주임을 한 줄 안내합니다."""
    prompt = USER_PROMPT % {"categories": "·".join(CATEGORIES), "people": "·".join(PEOPLE)}
    if video_collage:
        prompt += VIDEO_COLLAGE_PROMPT
    if want_location:
        prompt += LOCATION_PROMPT
    if hints:
        prompt += HINT_PROMPT % {"hints": "\n".join(f"- {h}" for h in hints)}
    if comment:
        prev = previous or {}
        lines = [("이전 설명", prev.get("caption")), ("이전 키워드", ", ".join(prev.get("tags") or [])),
                 ("이전 위치", prev.get("location"))]
        prompt += COMMENT_PROMPT % {"previous": "".join(f"{k}: {v}\n" for k, v in lines if v), "comment": comment}
    return prompt


# ---------------------------------------------------------------- 참고 정보 (폴더·파일 이름, 메모)

# 무엇을 찍었는지 말해 주지 않는 폴더 이름 (photo_dedupe 와 같은 기준)
_GENERIC_DIR = re.compile(
    r"^(dcim|camera|100andro|\d{3}[a-z_]{0,8}|pictures?|photos?|images?|사진|screenshots?|스크린샷|download(s)?|다운로드|"
    r"kakaotalk|카카오톡|temp|tmp|backup|백업|새\s*폴더(\s*\(\d+\))?|new folder|misc|기타|etc|sd\s*카드\s*#?\d*|sdcard\d*|"
    r"dcim\d*|저장된?\s*사진|all|모음|정리|미분류|\.photo_trash|\.trash)$", re.IGNORECASE)
_HINT_WORD = re.compile(r"[가-힣]{2,}|[A-Za-z]{3,}")
# 카메라·앱이 자동으로 붙이는 파일 이름 조각
_AUTO_NAME_WORDS = {"img", "dsc", "dscn", "dscf", "pxl", "mvimg", "kakaotalk", "screenshot", "photo", "image", "video",
                    "vid", "mov", "sam", "samsung", "edit", "edited", "copy", "burst", "cover", "portrait", "pano",
                    "jpg", "jpeg", "png", "heic", "mp4", "복사본", "사진", "동영상", "스크린샷", "카카오톡", "gopr", "dji"}
# 카메라가 넣는 의미 없는 EXIF 설명
_AUTO_DESC = re.compile(r"^(sony dsc|samsung csc|olympus digital camera|digital camera|screenshot|default|"
                        r"[\x00\s]*|.*digital camera)$", re.IGNORECASE)
MAX_HINT_LEN = 300
MAX_SUBTITLE_HINT_LEN = 400   # 동영상 음성 자막(photos.subtitle)을 힌트로 넣을 때 앞부분 길이 제한


def _fix_mojibake(text):
    """UTF-8 을 latin-1 로 잘못 읽어 깨진 글자를 되살립니다 (예: 'ì ì°ê°' → '한글'). 못 되살리면 그대로."""
    try:
        fixed = text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text
    return fixed


# 연도·정리 방식만 말하는 폴더 이름 조각 (예: 18년도(일별정리), 2019년, 월별)
_FILLER_DIR_WORDS = {"년도", "연도", "일별정리", "월별정리", "연도별", "날짜별", "일별", "월별", "정리", "폴더", "사진들"}


def _descriptive_dir(name):
    if not name or _GENERIC_DIR.match(name):
        return False
    return any(w not in _FILLER_DIR_WORDS for w in _HINT_WORD.findall(name))


def _descriptive_name(stem):
    """사람이 붙인 듯한 파일 이름인지. 한글 낱말, 또는 소문자가 섞인 영어 낱말이 있어야 합니다 (JGWQ1434 같은 건 제외)."""
    for w in _HINT_WORD.findall(stem):
        if w.lower() in _AUTO_NAME_WORDS:
            continue
        if re.match(r"[가-힣]", w) or (len(w) >= 4 and re.search(r"[a-z]", w)):
            return True
    return False


# AI 로 만든 이미지·동영상의 흔적. EXIF Software·XMP·파일 이름에 이것이 남아 있으면 모델에게 알려 주고,
# EXIF 에 있으면 화면에 안 보이더라도 확실한 근거로 보고 'AI생성' 태그를 반드시 붙입니다.
AI_TOOL_MARKERS = [
    ("comfyui", "ComfyUI"),
    ("stable diffusion", "Stable Diffusion"), ("stable-diffusion", "Stable Diffusion"),
    ("stablediffusion", "Stable Diffusion"), ("sdxl", "Stable Diffusion XL"),
    ("automatic1111", "AUTOMATIC1111"), ("invokeai", "InvokeAI"), ("novelai", "NovelAI"),
    ("midjourney", "Midjourney"),
    ("dall-e", "DALL·E"), ("dall·e", "DALL·E"), ("dall e", "DALL·E"), ("dalle", "DALL·E"),
    ("sora", "Sora"), ("wan2", "Wan 2.x"), ("ltx-video", "LTX-Video"), ("ltxvideo", "LTX-Video"),
    ("hunyuan", "HunyuanVideo"), ("kling", "Kling"), ("runway", "Runway"), ("imagen", "Imagen"),
    ("firefly", "Firefly"), ("nano banana", "Nano Banana"),
]
# 파일 이름에서 찾을 때는 우연히 겹치기 쉬운 이름(runway·kling·sora·imagen 등 — 여행 사진 이름에도 나옵니다)을 뺍니다
AI_NAME_MARKERS = {"comfyui", "stable diffusion", "stable-diffusion", "stablediffusion", "sdxl", "automatic1111",
                   "invokeai", "novelai", "midjourney", "dall-e", "dall·e", "dall e", "dalle", "wan2",
                   "ltx-video", "ltxvideo", "hunyuan", "nano banana"}
_AI_TOOL_NAMES = dict(AI_TOOL_MARKERS)


def ai_tool_evidence(software=None, exif_json=None, rel_paths=()):
    """EXIF Software·XMP(exif_json)·파일 이름에서 AI 생성 도구 흔적을 찾습니다.
    돌려주는 값: [(도구 이름, 근거)] — 근거는 'EXIF Software' | 'EXIF 정보' | '파일 이름'.
    근거가 '파일 이름' 뿐이면 짐작일 수 있으니 모델에게 알려 주기만 하고, EXIF 에 있으면 확실한 근거로 봅니다."""
    found = []

    def add(name, where):
        if name and name not in [n for n, _ in found]:
            found.append((name, where))

    sw = (software or "").lower()
    rest = (exif_json or "").lower()
    for marker, name in AI_TOOL_MARKERS:
        if marker in sw:
            add(name, "EXIF Software")
        elif marker in rest:
            add(name, "EXIF 정보")
    for rel in rel_paths or ():
        stem = os.path.splitext(str(rel).rsplit("/", 1)[-1])[0].lower()
        for marker in AI_NAME_MARKERS:
            if re.search(r"(?<![a-z0-9])" + re.escape(marker) + r"(?![a-z0-9])", stem):
                add(_AI_TOOL_NAMES[marker], "파일 이름")
                break
    return found


def ai_generated_evidence(conn, photo_id):
    """사진 한 장의 AI 생성 근거 [(도구 이름, 근거), ...] — photo_hints 와 태그를 붙일 때 같이 봅니다."""
    p = conn.execute("SELECT software, exif_json FROM photos WHERE id = ?", (photo_id,)).fetchone()
    if p is None:
        return []
    paths = [r[0] for r in conn.execute(
        "SELECT rel_path FROM photo_files WHERE photo_id = ? AND missing = 0 ORDER BY id", (photo_id,))]
    return ai_tool_evidence(p["software"], p["exif_json"], paths)


def with_ai_tag(tags, evidence, max_tags=DEFAULTS["max_tags"]):
    """EXIF Software·XMP 에 AI 생성 도구 이름이 있으면 'AI생성' 태그를 반드시 넣습니다.
    근거가 파일 이름뿐이면(우연히 겹칠 수 있음) 모델 판단에 맡기고 그대로 둡니다."""
    if not any(where != "파일 이름" for _, where in evidence or ()):
        return list(tags or [])
    return (["AI생성"] + [t for t in tags or [] if t != "AI생성"])[:max_tags]


def photo_hints(conn, photo_id, with_gps=False):
    """모델에 함께 보낼 참고 정보 목록. 뜻 있는 폴더·파일 이름, EXIF 설명, AI 생성 도구 흔적, 사람이 쓴 설명·태그, 그날 태그,
    동영상 음성 자막(photos.subtitle). with_gps: 위치를 물을 때만 GPS 좌표도 넣습니다."""
    p = conn.execute("SELECT sha256, taken_at, image_description, gps_latitude, gps_longitude, software, exif_json, subtitle "
                     "FROM photos WHERE id = ?", (photo_id,)).fetchone()
    if p is None:
        return []
    hints, seen = [], set()

    def add(label, value, limit=MAX_HINT_LEN):
        value = " ".join(str(value or "").split())[:limit]
        if value and value not in seen:
            seen.add(value)
            hints.append(f"{label}: {value}")

    paths = [r[0] for r in conn.execute(
        "SELECT rel_path FROM photo_files WHERE photo_id = ? AND missing = 0 ORDER BY id", (photo_id,))]
    for rel in paths:
        parts = rel.split("/")
        dirs = [d.strip() for d in parts[:-1] if _descriptive_dir(d.strip())]
        if dirs:
            add("폴더", " / ".join(dirs))
        stem = os.path.splitext(parts[-1])[0]
        if _descriptive_name(stem):
            add("파일 이름", stem)
    desc = _fix_mojibake((p["image_description"] or "").strip())
    if desc and not _AUTO_DESC.match(desc):
        add("사진에 저장된 설명", desc)
    # EXIF Software·XMP·파일 이름에 AI 생성 도구 이름이 남아 있으면 알려 줍니다 (화면에 안 보이는 근거)
    tools = ai_tool_evidence(p["software"], p["exif_json"], paths)
    if tools:
        add("AI 생성 도구 흔적", ", ".join(f"{name} ({where})" for name, where in tools))
    flags = conn.execute("SELECT note FROM photo_flags WHERE sha256 = ?", (p["sha256"],)).fetchone()
    if flags and (flags["note"] or "").strip():
        add("사람이 쓴 설명", flags["note"])
    user_tags = [r[0] for r in conn.execute(
        "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'user' ORDER BY rowid", (p["sha256"],))]
    if user_tags:
        add("사람이 붙인 태그", ", ".join(user_tags))
    if p["taken_at"]:
        day_tags = [r[0] for r in conn.execute("SELECT tag FROM day_tags WHERE date = ? ORDER BY tag", (p["taken_at"][:10],))]
        if day_tags:
            add("그날 기록한 태그", ", ".join(day_tags))
    # 동영상 음성 자막(Whisper)이 있으면 앞부분만 힌트로 보탭니다 (긴 자막은 토큰을 아끼려고 400자 제한)
    subtitle = " ".join((p["subtitle"] or "").split())
    if subtitle:
        add("음성 자막", subtitle, limit=MAX_SUBTITLE_HINT_LEN)
    lat, lon = p["gps_latitude"], p["gps_longitude"]
    if with_gps and lat is not None and lon is not None and (abs(lat) > 0.0001 or abs(lon) > 0.0001):
        add("GPS 좌표 (위도, 경도)", f"{lat:.6f}, {lon:.6f}")
    return hints


# 같은 뜻은 한 단어로 (모델이 정해진 단어를 안 지킬 때나, 예전 형식 결과를 다시 정리할 때)
TAG_SYNONYMS = {
    "아이": ["어린이", "아동", "남아", "여아", "소년", "소녀", "꼬마", "아이들", "어린아이", "유아", "남자아이", "여자아이"],
    "아기": ["신생아", "갓난아기", "영아", "베이비"],
    "어른": ["성인", "어른들"],
    "노인": ["할머니", "할아버지", "어르신"],
    "단체": ["사람들", "군중", "여러 사람", "단체사진", "단체 사진", "친구들"],
    "가족": ["가족사진", "가족 사진"],
    "음식": ["음식물", "요리", "식사 메뉴"],
    "음료": ["음료수", "드링크"],
    "식당": ["음식점", "레스토랑"],
    "식사": ["점심", "저녁 식사", "아침 식사", "점심 식사", "외식"],
    "자동차": ["차량", "승용차"],
    "강아지": ["개", "애완견", "반려견"],
    "tv": ["티비", "텔레비전", "tv 화면"],
    "스크린샷": ["캡처", "화면캡처", "화면 캡처", "스크린 샷"],
    "숲": ["산림", "숲속", "숲길"],
    "바다": ["바닷가"],
    "밤": ["야간", "밤하늘"],
    "놀이": ["장난", "놀이 활동"],
    "그림그리기": ["그림 그리기", "미술", "미술활동", "미술 활동"],
    "생일": ["생일파티", "생일 파티", "생일잔치"],
    "인물": ["셀카", "인물사진", "인물 사진"],
    "증명사진": ["증명 사진", "여권사진", "여권 사진", "반명함", "반명함사진", "반명함 사진", "민증사진", "신분증사진", "신분증 사진"],
    # AI 로 만든 이미지·동영상. 모델이 여러 말로 답해도 한 태그로 모읍니다 (영문 대소문자는 _clean_tag 가 맞춥니다)
    "AI생성": ["AI 생성", "AI생성물", "AI 생성물", "AI이미지", "AI 이미지", "AI영상", "AI 영상", "AI그림", "AI 그림",
             "생성형AI", "생성형 AI", "인공지능 생성", "인공지능생성", "AI아트", "AI 아트", "AI합성", "AI 합성"],
    # 포켓몬고 게임 화면·스크린캡처. 모델이 영문으로 답해도 한 태그 '포켓몬고' 로 모읍니다
    "포켓몬고": ["포켓몬 go", "포켓몬go", "포켓몬 GO", "포켓몬 Go", "pokemon go", "pokémon go", "pokego", "poke go",
             "pokemongo", "포고"],
}
# 찾을 때는 소문자로 (모델이 "AI 생성"·"ai생성" 처럼 섞어 답해도 같은 태그가 되게). 값(canonical)은 화면에 보일 그대로.
TAG_SYNONYM_MAP = {**{canon.lower(): canon for canon in TAG_SYNONYMS},
                   **{alias.lower(): canon for canon, aliases in TAG_SYNONYMS.items() for alias in aliases}}

# 너무 흔하거나 뜻이 없어 찾는 데 도움이 안 되는 단어
TAG_STOPWORDS = {
    "사진", "이미지", "장면", "모습", "배경", "사람", "남성", "여성", "남자", "여자", "기타", "물체", "물건", "사물", "장소",
    "공간", "활동", "작업", "기념촬영", "추억", "실내", "야외", "자연", "빛", "햇살", "조명", "그림자",
    "테이블", "탁자", "식탁", "책상", "의자", "바닥", "벽", "창문", "문", "천장", "타일", "손", "손목", "얼굴", "머리카락",
    "옷", "셔츠", "티셔츠", "후디", "재킷", "자켓", "바지", "모자", "신발",
    "미소", "웃음", "행복", "즐거움", "표정", "분위기", "휴식", "움직임", "색상", "색채", "색깔",
    "표면", "단색", "강렬함", "얼룩", "카펫", "타일 바닥", "테이블 다리", "정보", "컬러", "색감", "블루", "레드", "화이트", "블랙",
    # 모델이 빈 값 대신 쓰는 말
    "빈칸", "빈 문자열", "빈문자열", "공백", "없음", "해당 없음", "해당없음", "모름", "알 수 없음", "n/a", "none", "null",
}
_COLOR_TAG = re.compile(r"^(빨간|붉은|주황|노란|초록|녹|파란|푸른|남|보라|분홍|하얀|흰|검은|검정|회|갈|금|은|하늘|연두|청)색$")


def _clean_tag(t):
    """한 단어 정리: # 제거, 공백 정리, 영문 소문자, 같은 뜻은 대표 단어로. 버릴 단어면 None."""
    if not isinstance(t, str):
        return None
    t = re.sub(r"\s+", " ", t.strip().lstrip("#").strip(" .\"'")).lower()
    t = TAG_SYNONYM_MAP.get(t, t)
    # 정형 시스템 태그는 정식 이름(AI생성 등)으로 통일합니다
    t = pst.normalize_tag(t)
    if not t or len(t) > MAX_TAG_LEN or t.lower() in TAG_STOPWORDS or _COLOR_TAG.match(t):
        return None
    return t


# ---------------------------------------------------------------- 사람 사진인지

def _has_person_tag(tags):
    """키워드에 '사람이 찍힌 사진'을 가리키는 말이 있는지 (인물·증명사진·셀카·커플·웨딩·아내·친구들 …).
    사람이 붙인 태그는 같은 뜻 합치기를 거치지 않고 쉼표로 여러 낱말이 붙어 있을 수도 있으므로,
    같은 뜻 합치기(TAG_SYNONYMS)를 거친 말과 낱말 하나하나를 모두 PERSON_TAGS 와 비교합니다.
    TAG_STOPWORDS(사람·남자·여자 등)는 여기서 빼지 않습니다 — 사람 사진 판정에는 그 낱말들이 꼭 필요합니다."""
    for t in tags or []:
        if not isinstance(t, str):
            continue
        s = t.strip().lower().lstrip("#")
        if not s:
            continue
        norm = TAG_SYNONYM_MAP.get(s, s)
        if norm in PERSON_TAGS or s in PERSON_TAGS:
            return True
        for word in re.split(r"[\s,/·&+]+", s):
            if word and (TAG_SYNONYM_MAP.get(word, word) in PERSON_TAGS or word in PERSON_TAGS):
                return True
    return False


def _caption_has_person(caption):
    """사진 설명(caption)만 보고도 사람이 있는지 추정합니다.
    '사람이 없는 해변', '인물이 없는 풍경' 처럼 사람이 없다고 말한 부분은 먼저 지우고,
    남은 설명에서 사람을 가리키는 낱말(남자·아이·엄마·셀카·얼굴·뒷모습, 웃고 있·서 있·앉아 있·손을 잡 …)을 찾습니다.
    아이스크림·아이폰·딸기 같은 사물 낱말은 걸리지 않게 막아 두었습니다."""
    text = str(caption or "")
    if not text.strip():
        return False
    text = _CAPTION_PERSON_NEG.sub(" ", text)
    return bool(_CAPTION_PERSON_RE.search(text))


def _raw_has_person(parsed):
    """모델 원본 응답(JSON)이 사람 사진이라고 말하는지: has_person == true, people 이 비어 있지 않음,
    category 에 '인물' 이 들어 있음(‘풍경·인물’ 같은 여러 낱말 포함), 또는 원본 설명에 사람을 가리키는 낱말."""
    if not isinstance(parsed, dict):
        return False
    if _parsed_flag(parsed.get("has_person")):
        return True
    if _caption_has_person(parsed.get("caption")):
        return True
    people = parsed.get("people")
    if isinstance(people, list) and any(isinstance(p, str) and p.strip() for p in people):
        return True
    if isinstance(people, str) and people.strip():
        return True
    cat = parsed.get("category")
    for v in (cat if isinstance(cat, list) else [cat]):
        if isinstance(v, str) and "인물" in [c.strip() for c in re.split(r"[·,/|]", v)]:
            return True
    # 모델이 준 원본 태그에는 '남자'·'사람' 처럼 TAG_STOPWORDS 로 저장할 때 빠지는 낱말도 있습니다
    if isinstance(parsed.get("tags"), list) and _has_person_tag(parsed.get("tags")):
        return True
    return False


WOL_COOLDOWN = wol.COOLDOWN_SECONDS   # 연결 끊김이 잇따라도 매직 패킷은 이 간격을 두고 다시 보냅니다


class LLMError(Exception):
    """fatal=True 면 서버·설정 문제라 다음 사진을 시도해도 소용없음."""

    def __init__(self, msg, fatal=False, retry=False):
        super().__init__(msg)
        self.fatal = fatal
        self.retry = retry  # 연결 끊김: PC 가 잠깐 잠들었거나 재시작 중일 수 있어 기다렸다 다시 시도


class ImagePrepareError(LLMError):
    """사진 파일을 읽지 못함 — 사진 탓이므로 실패로 기록하고 다음 사진으로."""

    def __init__(self, msg):
        super().__init__(msg)


# ---------------------------------------------------------------- 설정·연결

def load_ai_config():
    with open(pix.CONFIG_PATH, encoding="utf-8") as f:
        cfg = dict(DEFAULTS, **(json.load(f).get("photo_ai") or {}))
    try:
        from shared_credentials import load_shared_environment
        load_shared_environment()
    except Exception:
        pass
    # 주소는 config.json photo_ai.base_url → 환경 변수 PHOTO_AI_BASE_URL 순으로 봅니다 (기본값 없음)
    cfg["base_url"] = str(cfg.get("base_url") or os.environ.get("PHOTO_AI_BASE_URL", "") or "").strip().rstrip("/")
    cfg["token"] = os.environ.get("LLM_DASHBOARD_TOKEN", "").strip()
    return cfg


def llm_host_reachable(base_url, timeout=2.0):
    """LLM Dashboard 의 호스트:포트가 TCP 로 열려 있는지 (PC 가 깨어났는지 확인).
    열려 있으면(PC 가 실제로 응답하면) 깨우기 실패 쿨다운을 즉시 해제합니다."""
    try:
        u = urlparse(base_url if "://" in str(base_url) else "http://" + str(base_url))
        host = u.hostname
        port = u.port or (443 if u.scheme == "https" else 80)
        if not host:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            try:
                wol.notify_awake()
            except Exception:
                pass
            return True
    except (OSError, ValueError):
        return False


def wake_llm_pc(cfg=None, poll_interval=wol.POLL_INTERVAL, log=None, ignore_cooldown=False):
    """LLM Dashboard PC 가 잠들었을 때 Wake-on-LAN 으로 깨워 포트가 열릴 때까지 기다립니다.
    설정(config.json llm_wol)에 MAC 이 없거나 꺼져 있으면 아무것도 하지 않고 False. 깨어났으면 True.
    깨우기 실패 쿨다운(기본 30분) 중에는 자동으로 다시 패킷을 보내지 않고 조용히 False —
    ignore_cooldown=True(수동 실행)면 쿨다운을 무시하고 다시 시도합니다."""
    wcfg = wol.load_wol_config()
    if not wol.is_configured(wcfg):
        return False
    base = (cfg or {}).get("base_url") or DEFAULTS["base_url"]
    if not base:
        return False
    say = log if log is not None else (lambda msg: print(msg, flush=True))
    return wol.wake_and_wait(lambda: llm_host_reachable(base), timeout=wcfg.get("wait_seconds"),
                             poll_interval=poll_interval, cfg=wcfg, cooldown=WOL_COOLDOWN, log=say,
                             ignore_cooldown=ignore_cooldown)


def _is_connection_failure(exc):
    """PC 잠듦·연결 거부·타임아웃처럼 '깨우면 다시 될 수 있는' 연결 오류인지.
    401/403 토큰 오류는 응답을 받은 뒤 따로 처리하므로 여기 해당하지 않습니다."""
    import requests
    return isinstance(exc, (requests.ConnectionError, requests.Timeout))


def _source_from_path(path):
    """기록에 남길 호출 출처 기본값."""
    if path.startswith("/audio/"):
        return "stt"
    if path.startswith("/faces/"):
        return "faces"
    if path.startswith("/models"):
        return "models"
    return "photo_ai"


def _record_success(source, started):
    try:
        llm_health.record_success(source, latency_ms=(time.monotonic() - started) * 1000)
    except Exception:
        pass
    try:
        wol.notify_awake()   # PC 가 응답했으니 깨우기 실패 쿨다운을 즉시 해제합니다
    except Exception:
        pass


def _record_disconnect(source, error):
    try:
        llm_health.record_disconnect(source, error)
    except Exception:
        pass


def _request(cfg, method, path, source=None, allow_wol=None, **kw):
    """LLM Dashboard 에 요청을 보냅니다.

    연결이 끊기면(PC 잠듦·재시작) 기본으로 Wake-on-LAN 으로 깨워 한 번 더 보내지만,
    얼굴 인식(/faces/* · source="faces") 경로는 절대 PC 를 깨우지 않습니다(allow_wol 기본 False).
    PC 가 꺼져 있으면 얼굴 인식은 WoL 없이 Pi 로컬 CPU 로 처리합니다. allow_wol=True/False 로 명시할 수도 있습니다.
    """
    import requests
    if not cfg.get("base_url"):
        raise LLMError("photo_ai.base_url 이 설정되지 않았습니다. config.json 의 photo_ai.base_url "
                       "(또는 환경 변수 PHOTO_AI_BASE_URL)에 LLM Dashboard 주소를 적어 주세요 "
                       "(예: http://<llm-dashboard-host>:8770/v1)", fatal=True)
    if not cfg["token"]:
        raise LLMError(".env 에 LLM_DASHBOARD_TOKEN 이 없습니다 (LLM Dashboard 관리자 탭에서 발급)", fatal=True)
    src = source or _source_from_path(path)
    if allow_wol is None:
        # 얼굴 인식 경로는 WoL 금지 — PC 가 꺼져 있으면 로컬 CPU 로만 처리합니다.
        allow_wol = not (src == "faces" or str(path).startswith("/faces/"))
    started = time.monotonic()
    url = cfg["base_url"] + path
    headers = {"Authorization": f"Bearer {cfg['token']}"}
    try:
        resp = requests.request(method, url, timeout=cfg["timeout"], headers=headers, **kw)
    except requests.RequestException as exc:
        # PC(LLM)가 잠들었거나 연결이 끊긴 경우: MAC 이 설정돼 있으면 깨워서 한 번 더 보냅니다.
        # (토큰이 거부된 401/403 은 응답을 받은 뒤의 일이라 여기서 WoL 을 보내지 않습니다)
        try:
            woken = bool(allow_wol) and _is_connection_failure(exc) and wake_llm_pc(cfg)
        except Exception as wol_exc:   # WoL 전송 실패로 본래의 연결 오류를 가리지 않습니다
            print(f"[!] Wake-on-LAN 오류: {wol_exc}", flush=True)
            woken = False
        if woken:
            print(f"[*] PC(LLM)가 깨어나 {method} {path} 요청을 다시 보냅니다", flush=True)
            try:
                resp = requests.request(method, url, timeout=cfg["timeout"], headers=headers, **kw)
            except requests.RequestException as exc2:
                _record_disconnect(src, f"{type(exc2).__name__}: {exc2}")
                raise LLMError(f"LLM Dashboard 에 연결하지 못했습니다 ({cfg['base_url']}): {type(exc2).__name__}",
                               fatal=True, retry=True)
        else:
            _record_disconnect(src, f"{type(exc).__name__}: {exc}")
            raise LLMError(f"LLM Dashboard 에 연결하지 못했습니다 ({cfg['base_url']}): {type(exc).__name__}", fatal=True, retry=True)
    if resp.status_code == 401 or resp.status_code == 403:
        raise LLMError(f"토큰이 거부됐습니다 ({resp.status_code}): {resp.text[:200]}", fatal=True)
    if resp.status_code == 409:
        raise LLMError(f"모델이 올라가 있지 않습니다 (LLM Dashboard 관리자가 올려야 함): {resp.text[:200]}", fatal=True)
    if resp.status_code >= 500:
        _record_disconnect(src, f"HTTP {resp.status_code}: {resp.text[:160]}")
        raise LLMError(f"LLM Dashboard 오류 {resp.status_code}: {resp.text[:300]}")
    if resp.status_code >= 400:
        raise LLMError(f"요청 오류 {resp.status_code}: {resp.text[:300]}", fatal=True)
    try:
        result = resp.json()
    except ValueError as exc:   # 응답이 중간에 끊겨 JSON 이 깨진 경우
        _record_disconnect(src, f"응답 끊김({type(exc).__name__})")
        raise LLMError(f"LLM Dashboard 응답을 해석하지 못했습니다 (HTTP {resp.status_code})", retry=True)
    _record_success(src, started)
    return result


def list_models(cfg):
    return _request(cfg, "GET", "/models").get("data", [])


def pick_model(cfg, override=None):
    """쓸 모델 이름. 지정한 모델이 없거나 안 올라가 있으면 LLMError(fatal).
    연결 실패(PC 잠듦)면 list_models → _request 가 MAC 설정이 있을 때 Wake-on-LAN 으로 깨워 다시 확인합니다."""
    want = override or cfg.get("model")
    models = list_models(cfg)
    if want:
        m = next((m for m in models if m.get("id") == want), None)
        if m is None:
            raise LLMError(f"모델 {want} 이 LLM Dashboard 에 없습니다. `photo_ai.py models` 로 확인하세요.", fatal=True)
        if m.get("loaded") is False:
            raise LLMError(f"모델 {want} 이 올라가 있지 않습니다. LLM Dashboard 관리자 탭에서 올려 주세요.", fatal=True)
        return want
    loaded = [m["id"] for m in models if m.get("kind") == "vision" and m.get("loaded")]
    if not loaded:
        raise LLMError("올라가 있는 비전 모델이 없습니다. LLM Dashboard 에서 비전 모델(예: gemma3:4b)을 올리거나 "
                       "config.json 의 photo_ai.model 을 지정하세요.", fatal=True)
    return loaded[0]


# ---------------------------------------------------------------- 이미지 준비·분석

def prepare_image(src, max_side, rotation=0, duration=None):
    """원본(사진 또는 동영상 대표 장면)을 긴 변 max_side 의 JPEG 바이트로. EXIF 방향과 대시보드 보기 회전을 반영합니다.
    동영상은 길이(duration, 없으면 ffprobe 로 확인)가 3초보다 길면 20%·50%·80% 3개 장면 콜라주를 씁니다."""
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    if Path(src).suffix.lower() in pix.VIDEO_EXTENSIONS:
        opened = pix.video_collage(src, max_side, duration=duration)
    else:
        opened = pix.open_image_for_read(src)   # RAW 는 짝 JPG 또는 내장 미리보기 JPEG
    with opened as img:
        img.draft("RGB", (max_side, max_side))
        img = ImageOps.exif_transpose(img)
        if rotation:
            img = img.rotate(-rotation, expand=True)
        img.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=85)
    return buf.getvalue()


def _extract_json(text):
    """모델 응답에서 JSON 객체를 꺼냅니다 (코드블록·앞뒤 설명·<think> 가 섞여 있어도)."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.M).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except ValueError:
            pass
    return _salvage_json(text)


def _salvage_json(text):
    """깨진 JSON(같은 글자를 되풀이하다 끊김, 쉼표 대신 세미콜론 등)에서 온전한 항목만 건집니다. caption 이 없으면 None."""
    out = {}
    for key, value in re.findall(r'"(caption|category|place|activity|text|location)"\s*:\s*("(?:[^"\\]|\\.)*")', text, flags=re.S):
        try:
            out.setdefault(key, json.loads(value, strict=False))
        except ValueError:
            pass
    for key, value in re.findall(r'"(people|tags)"\s*:\s*(\[[^\[\]]*\])', text):
        try:
            out.setdefault(key, json.loads(value))
        except ValueError:
            pass
    return out if str(out.get("caption") or "").strip() else None


def normalize_tags(tags, max_tags):
    """키워드 목록 정리: 한 단어씩 _clean_tag, 중복 제거, 최대 max_tags 개."""
    if isinstance(tags, str):
        tags = re.split(r"[,#\n]", tags)
    out = []
    for t in tags or []:
        t = _clean_tag(t)
        if t and t not in out:
            out.append(t)
    return out[:max_tags]


def tags_from_parsed(parsed, max_tags):
    """모델 응답(JSON)의 항목들을 키워드 목록으로: 사진 종류, 사람, 장소, 활동, 그 밖의 대상 순.
    사진 종류·사람은 정해진 단어만 받습니다 (예전 형식 응답은 tags 만 있어도 됩니다).
    '풍경·인물' 처럼 사진 종류가 여러 개면 '인물' 을 빠뜨리지 않고 함께 넣습니다.
    has_person 이 true 이거나 people 이 비어 있지 않으면 '인물' 또는 해당 people 키워드가 반드시 들어갑니다."""
    def as_list(v):
        return v if isinstance(v, list) else ([v] if isinstance(v, str) else [])
    # "인물·풍경" 처럼 여러 개를 붙여 쓰면 정해진 사진 종류만 골라 냅니다
    cats = [c.strip() for v in as_list(parsed.get("category")) if isinstance(v, str) for c in re.split(r"[·,/|]", v)]
    cats_found = list(dict.fromkeys(c for c in cats if c in CATEGORIES))
    if "인물" in cats_found:
        category = ["인물"] + [c for c in cats_found if c != "인물"][:1]   # '풍경·인물' → ['인물', '풍경']
    else:
        category = cats_found[:1]
    people = [TAG_SYNONYM_MAP.get(p.strip(), p.strip()) for p in as_list(parsed.get("people")) if isinstance(p, str)]
    people = list(dict.fromkeys(p for p in people if p in PEOPLE))
    has_person = (_parsed_flag(parsed.get("has_person")) or bool(people) or "인물" in cats_found
                  or _has_person_tag(as_list(parsed.get("tags"))))
    ordered = category + people + as_list(parsed.get("place")) + as_list(parsed.get("activity"))
    if has_person and not _has_person_tag(ordered):
        ordered = ["인물"] + ordered   # category 가 풍경·음식 등이어도 사람이 보이면 '인물' 을 남깁니다
    return normalize_tags(ordered + as_list(parsed.get("tags")), max_tags)


def _ask_local(cfg, model, jpeg, prompt):
    """LLM Dashboard 의 비전 모델에 물어 응답 글자를 돌려줍니다."""
    data_url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
    body = {
        "model": model,
        "stream": False,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]},
        ],
    }
    resp = _request(cfg, "POST", "/chat/completions", json=body, source="photo_ai")
    try:
        return resp["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise LLMError(f"응답 형식이 예상과 다릅니다: {json.dumps(resp, ensure_ascii=False)[:300]}")


def summarize_day(cfg, day, material, photo_count, model=None):
    """그날 사진들의 설명·태그·시각·위치를 모은 기록(material)으로 하루 요약(한국어 2~4문장)을 만듭니다.
    사진 분석과 같은 LLM Dashboard 설정(cfg)을 씁니다. model 이 GEMINI 면 Gemini 로 요약합니다.
    돌려주는 값: (요약 글, 쓴 모델). 실패하면 LLMError."""
    user = (f"날짜: {day}\n사진 수: {photo_count}장\n\n사진 기록:\n{material}\n\n"
            "위 기록을 바탕으로 이 날의 하루를 2~4문장으로 요약해 주세요.")
    if model == GEMINI:
        text, used = _ask_gemini_text(cfg, user, DAY_SUMMARY_SYSTEM_PROMPT, json_mode=False,
                                      feature="day_summary", ref=day)
        text = _clean_summary_text(text)
        if not text:
            raise LLMError("모델이 빈 요약을 돌려줬습니다")
        return text[:DAY_SUMMARY_MAX_LEN], used
    model = model or pick_model(cfg)
    body = {
        "model": model,
        "stream": False,
        "temperature": 0.4,
        "messages": [
            {"role": "system", "content": DAY_SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ],
    }
    resp = _request(cfg, "POST", "/chat/completions", json=body, source="day_summary")
    try:
        text = resp["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise LLMError(f"응답 형식이 예상과 다릅니다: {json.dumps(resp, ensure_ascii=False)[:300]}")
    text = _clean_summary_text(text)
    if not text:
        raise LLMError("모델이 빈 요약을 돌려줬습니다")
    return text[:DAY_SUMMARY_MAX_LEN], model


def _clean_summary_text(text):
    """요약 응답 정리: 생각 풀기(<think>…), 코드블록 표시, 양 끝 공백·불릿·문장별 양쪽 따옴표 제거."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    text = re.sub(r"^```[^\n]*\n?|\n?```$", "", text, flags=re.M).strip()
    lines = []
    for ln in text.splitlines():
        ln = re.sub(r"^\s*[-*\u2022]\s+", "", ln).strip().strip('"\u201c\u201d\u2018\u2019').strip()
        if ln:
            lines.append(ln)
    return re.sub(r"[ \t]+", " ", " ".join(lines)).strip()


def _gemini_usage_record(feature, model, status, data_or_usage=None, latency_ms=0, ref="", error=""):
    """Gemini 사용 기록 한 건 (tools/gemini_usage.py). 기록이 실패해도 호출에 영향이 없습니다.
    data_or_usage: Gemini 응답 JSON 전체 또는 usageMetadata dict."""
    try:
        import gemini_usage
        usage = None
        if isinstance(data_or_usage, dict):
            if isinstance(data_or_usage.get("usageMetadata"), dict):
                usage = data_or_usage["usageMetadata"]
            elif any(k in data_or_usage for k in ("promptTokenCount", "candidatesTokenCount", "totalTokenCount")):
                usage = data_or_usage
        gemini_usage.record_gemini_usage(feature, model, status, usage_metadata=usage,
                                         latency_ms=latency_ms, ref=ref, error=error)
    except Exception:
        pass


def _gemini_error_status(resp):
    """HTTP 응답(200 아닌 것)을 gemini_usage 상태로: (status, error)."""
    code = resp.status_code
    if code == 429:
        return "rate_limit", "HTTP 429 한도 도달"
    if code in (401, 403) or (code == 400 and "API_KEY_INVALID" in (resp.text or "")):
        return "auth_error", f"HTTP {code}"
    return "error", f"HTTP {code}"


def _ask_gemini(cfg, jpeg, prompt, ref=""):
    """Gemini 에 물어 (응답 글자, 답한 모델). 한도에 걸리거나 없는 모델이면 다음 모델로 넘어갑니다."""
    return _ask_gemini_body(cfg, {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [
            {"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(jpeg).decode("ascii")}},
            {"text": prompt},
        ]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }, feature="photo_analyze", ref=ref)


SYSTEM_PROMPT_TEXT = "너는 주어진 글을 꼼꼼히 읽고 한국어로 정리해 주는 도우미다. 반드시 JSON 객체 하나만 출력한다."


def _ask_gemini_text(cfg, prompt, system, json_mode=True, feature="text", ref=""):
    """Gemini 에 글만 보내 (응답 글자, 답한 모델). _ask_gemini 와 같은 모델 순회·실패/한도 처리를 합니다."""
    gen = {"temperature": 0.1}
    if json_mode:
        gen["responseMimeType"] = "application/json"
    return _ask_gemini_body(cfg, {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": gen,
    }, feature=feature, ref=ref)


def _ask_gemini_body(cfg, body, feature="text", ref=""):
    """Gemini generateContent 호출 공통 몸체. 모델을 돌며 한도·서버 오류면 다음 모델로 넘어갑니다.
    호출마다 latency 를 재고 gemini_status(한도 도달) 와 gemini_usage_log(사용 히스토리)에 남깁니다."""
    import requests
    import gemini_status
    key = os.environ.get("GEMINI_API_KEY", "").strip()   # load_ai_config 가 .env 를 읽어 둠
    if not key:
        raise LLMError(".env 에 GEMINI_API_KEY 가 없습니다", fatal=True)
    models = cfg.get("gemini_models") or DEFAULTS["gemini_models"]
    last = "모델이 설정되지 않았습니다"
    for model in [models] if isinstance(models, str) else models:
        resp, latency_ms = None, 0
        for wait in (2, 0):   # 서버 오류면 한 번만 더
            started = time.monotonic()
            try:
                resp = requests.post(GEMINI_URL.format(model=model), headers={"x-goog-api-key": key}, json=body, timeout=90)
            except requests.RequestException as exc:
                _gemini_usage_record(feature, model, "error", latency_ms=int((time.monotonic() - started) * 1000),
                                     ref=ref, error=type(exc).__name__)
                resp, last = None, f"{model}: {type(exc).__name__}"
                break
            latency_ms = int((time.monotonic() - started) * 1000)
            gemini_status.record(model, resp)
            if resp.status_code != 200:
                status, err = _gemini_error_status(resp)
                _gemini_usage_record(feature, model, status, latency_ms=latency_ms, ref=ref, error=err)
            if resp.status_code < 500:
                break
            time.sleep(wait)
        if resp is None:
            continue
        if resp.status_code in (401, 403) or (resp.status_code == 400 and "API_KEY_INVALID" in (resp.text or "")):
            raise LLMError(f"Gemini 인증 실패 ({resp.status_code}). GEMINI_API_KEY 를 확인하세요", fatal=True)
        if resp.status_code != 200:
            last = f"{model}: " + ("한도 도달" if resp.status_code == 429 else f"HTTP {resp.status_code} {resp.text[:120]}")
            continue
        try:
            data = resp.json()
        except ValueError:
            _gemini_usage_record(feature, model, "error", latency_ms=latency_ms, ref=ref, error="응답 JSON 아님")
            last = f"{model}: 응답 JSON을 읽지 못했습니다"
            continue
        parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if text:
            _gemini_usage_record(feature, model, "ok", data, latency_ms=latency_ms, ref=ref)
            return text, model
        reason = (data.get("promptFeedback") or {}).get("blockReason") or (data.get("candidates") or [{}])[0].get("finishReason")
        _gemini_usage_record(feature, model, "error", data, latency_ms=latency_ms, ref=ref,
                             error=f"빈 답 ({reason or '이유 모름'})")
        last = f"{model}: 답이 비어 있습니다 ({reason or '이유 모름'})"
    raise LLMError(f"Gemini 요청 실패 ({last})", fatal=True)


def ask_text(cfg, prompt, system=None, engine="gemini", model=None, feature="text", ref="", source=None):
    """글만 있는 프롬프트를 LLM 에 보내 (응답 글자, 쓴 모델)을 돌려줍니다.
    engine='gemini' → Gemini(GEMINI_API_KEY, config.json photo_ai.gemini_models),
    engine='local' → LLM Dashboard /chat/completions (토큰·주소는 사진 분석과 같은 cfg).
    feature·ref 는 Gemini 사용 기록(gemini_usage_log)에 남는 기능 이름·짧은 참조입니다. 실패하면 LLMError."""
    system = system or SYSTEM_PROMPT_TEXT
    if engine == "gemini":
        return _ask_gemini_text(cfg, prompt, system, feature=feature, ref=ref)
    model = model or pick_model(cfg)
    body = {
        "model": model,
        "stream": False,
        "temperature": 0.1,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
    }
    resp = _request(cfg, "POST", "/chat/completions", json=body,
                    source=source or (feature if feature and feature != "text" else "chat"))
    try:
        text = resp["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise LLMError(f"응답 형식이 예상과 다릅니다: {json.dumps(resp, ensure_ascii=False)[:300]}")
    if not text.strip():
        raise LLMError("모델이 빈 답을 돌려줬습니다")
    return text, model


def _parsed_sensitive(value):
    """모델이 sensitive 에 true(불리언) 또는 "true"(글자)로 답했을 때만 참. 그 밖의 값·빈 값은 거짓."""
    if value is True:
        return True
    return isinstance(value, str) and value.strip().lower() == "true"


def _parsed_flag(value):
    """모델이 has_person 같은 참/거짓 항목에 true(불리언) · "true" · "yes" · "1" 로 답했을 때만 참."""
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "y", "1")
    return False


def analyze_bytes(cfg, model, jpeg, hints=None, comment=None, previous=None, want_location=False, ref="", video_collage=False):
    """이미지 바이트를 모델에 보내 {"caption", "tags", "text", "sensitive", "has_person", "raw", "model"} 을 돌려줍니다 (want_location 이면 "location" 도).
    model 이 GEMINI 면 Gemini 에, 아니면 LLM Dashboard 에 묻습니다. 해석 실패는 LLMError.
    video_collage=True 면 동영상 3개 장면 콜라주임을 프롬프트에 한 줄 안내합니다.
    has_person: 모델이 사람이 보인다고 답했거나, 저장 태그·설명에 사람이 보이는 경우 참."""
    prompt = build_prompt(hints, comment, previous, want_location, video_collage=video_collage)
    if model == GEMINI:
        raw, model = _ask_gemini(cfg, jpeg, prompt, ref=ref)
    else:
        raw = _ask_local(cfg, model, jpeg, prompt)
    parsed = _extract_json(raw)
    if not isinstance(parsed, dict) or not str(parsed.get("caption") or "").strip():
        raise LLMError(f"응답에서 JSON 을 찾지 못했습니다: {raw[:300]}")
    caption = str(parsed.get("caption")).strip()
    tags = tags_from_parsed(parsed, cfg["max_tags"])
    out = {
        "caption": caption,
        "tags": tags,
        "text": str(parsed.get("text") or "").strip() or None,
        "sensitive": _parsed_sensitive(parsed.get("sensitive")),
        "has_person": bool(_parsed_flag(parsed.get("has_person")) or _raw_has_person(parsed)
                           or _has_person_tag(tags) or _caption_has_person(caption)),
        "raw": raw,
        "model": model,
    }
    if want_location:
        loc = parsed.get("location")
        loc = " ".join(loc.split())[:200] if isinstance(loc, str) else ""
        out["location"] = None if loc.lower() in _EMPTY_LOCATION else loc
    return out


# ---------------------------------------------------------------- DB 기록

def save_result(conn, sha256, model, result=None, error=None, photo_id=None):
    """분석 결과를 짧은 BEGIN IMMEDIATE 트랜잭션으로 기록하고, 잠기면 지수 백오프로 다시 시도합니다."""
    return pix.with_db_retry(
        conn,
        lambda: _save_result_body(conn, sha256, model, result=result, error=error, photo_id=photo_id),
        immediate=True)


def _save_result_body(conn, sha256, model, result=None, error=None, photo_id=None):
    """분석 결과(또는 실패 사유)를 기록합니다. 사람이 붙인 키워드(source=user)는 그대로 둡니다.
    위치를 묻지 않은 결과(location 키 없음)면 전에 알아낸 위치를 남겨 둡니다.
    AI 가 민감 표시를 새로 붙였으면 자동 처리 기록(photo_auto_log)에도 남깁니다 — 아래 커밋에 함께 들어갑니다.
    민감 표시를 1 → 0 으로 자동으로 푸는 일은 절대 하지 않습니다 (관리자 승인 후에만 해제).
    🔒 수동 교정으로 잠긴 행(photo_ai.locked = 1)은 덮어쓰지 않습니다 — 설명·AI 태그·나머지 기록 모두 그대로 둡니다.
    photo_id: 기록에 남길 사진 id (없으면 sha256 으로 찾습니다)."""
    now = pix.now_iso()
    if conn.execute("SELECT 1 FROM photo_ai WHERE sha256 = ? AND COALESCE(locked, 0) = 1",
                    (sha256,)).fetchone() is not None:
        # 잠긴 사진 — AI 재분석 결과로 설명·AI 태그를 덮어쓰지 않습니다
        if conn.in_transaction:
            conn.commit()
        return
    if result is None:
        conn.execute(
            """INSERT INTO photo_ai (sha256, model, error, analyzed_at) VALUES (?, ?, ?, ?)
               ON CONFLICT(sha256) DO UPDATE SET model = excluded.model, error = excluded.error,
                   analyzed_at = excluded.analyzed_at
               WHERE photo_ai.caption IS NULL AND COALESCE(photo_ai.locked, 0) = 0""",   # 성공한 결과·잠긴 행은 실패로 덮어쓰지 않음
            (sha256, model, error[:500], now))
    else:
        cur = conn.execute(
            """INSERT INTO photo_ai (sha256, model, caption, text_in_image, raw, error, analyzed_at, hints, comment, location)
               VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
               ON CONFLICT(sha256) DO UPDATE SET model = excluded.model, caption = excluded.caption,
                   text_in_image = excluded.text_in_image, raw = excluded.raw, error = NULL,
                   analyzed_at = excluded.analyzed_at, hints = excluded.hints, comment = excluded.comment,
                   location = CASE WHEN ? THEN excluded.location ELSE photo_ai.location END
               WHERE COALESCE(photo_ai.locked, 0) = 0""",
            (sha256, model, result["caption"], result["text"], result["raw"], now,
             "\n".join(result.get("hints") or []) or None, result.get("comment") or None, result.get("location"),
             "location" in result))
        if cur.rowcount == 0:
            # 그사이 잠긴 행(WHERE 절에 걸려 갱신 안 됨) — AI 태그 삭제·재삽입과 나머지 기록을 건너뜁니다
            conn.commit()
            return
        # 파일 이름·폴더 경로나 이번 AI 결과(설명·사진 속 글자·태그)에 포켓몬고 흔적이 있으면 '포켓몬고' 태그를 붙입니다
        tags = list(result["tags"])
        evidence = pix.pokemon_go_evidence_for_photo(
            conn, sha256, photo_id=photo_id,
            extra_texts=[result.get("caption"), result.get("text"), result.get("raw")],
            extra_tags=tags, include_db_ai=False)
        tags = pix.with_pokemon_go_tag(tags, evidence)
        conn.execute("DELETE FROM photo_tags WHERE sha256 = ? AND source = 'ai'", (sha256,))
        conn.executemany("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                         [(sha256, pst.normalize_tag(t)) for t in tags if pst.normalize_tag(t)])
        # 🇰🇷 사진 속 글자·AI 설명에서 한국 주민등록번호 형식이 보이면 '주민번호' 시스템 태그를 붙입니다.
        #   번호 원문은 태그·기록에 남기지 않습니다 (bool 판별만).
        rrn = pst.tag_rrn_if_found(conn, sha256, result.get("text"), result.get("caption"))
        if rrn["added"]:
            rrn_pid, _ = _photo_ref(conn, sha256, photo_id)
            if rrn_pid:
                pix.record_photo_history(conn, rrn_pid, "auto_tagged", actor="AI", model=model,
                                         detail="주민등록번호 형식 감지 — #주민번호 (시스템 태그)")
        # 🏷️ 사진 속 글자에서 쿠폰성 문구가 보이거나, 이미 검출된 바코드·QR 캐시와 쿠폰 문구가 조합되면 '쿠폰' 시스템 태그를 붙입니다.
        coupon = pst.tag_coupon_from_photo_ai(conn, sha256, result.get("text"))
        if coupon.get("added") or coupon.get("upgraded"):
            coupon_pid, _ = _photo_ref(conn, sha256, photo_id)
            if coupon_pid:
                pix.record_photo_history(conn, coupon_pid, "auto_tagged", actor="AI", model=model,
                                         detail="사진 속 글자 쿠폰 문구 감지 — #쿠폰 (시스템 태그)")
        # 나체 사진으로 나오면 민감 사진으로 표시해 목록·썸네일에서 숨깁니다 (관리자 2차 비밀번호로만 보임).
        # 민감 표시를 붙이는 것만 자동으로 합니다 — 1 → 0 으로 자동으로 푸는 일은 하지 않습니다.
        # 사람이 안 찍혔다고 AI 가 본 민감 사진은 대시보드 🛠 사진 관리 → 🛡️ 민감 사진 검토에 추천으로 올라가고,
        # 관리자가 명시적으로 승인한 사진만 풉니다 (approve_unmark_sensitive).
        # 분석에 실패한 경우는 위에서 갈라 처리합니다.
        if result.get("sensitive") is True:
            was_sensitive = bool(conn.execute(
                "SELECT 1 FROM photo_flags WHERE sha256 = ? AND sensitive = 1", (sha256,)).fetchone())
            pix.mark_sensitive(conn, [sha256])
            if not was_sensitive:       # 이미 민감이던 사진은 새로 한 일이 아니므로 남기지 않습니다
                pid, target = _photo_ref(conn, sha256, photo_id)
                pix.record_auto_log(conn, "auto_mark_sensitive", target=target, photo_id=pid, sha256=sha256,
                                    detail="AI 분석에서 나체로 보인다고 나와 민감 지정")
                pix.record_photo_history(conn, pid, "sensitive_changed", actor="AI", model=model,
                                         detail="AI 분석에서 나체로 보인다고 나와 민감 지정")
        # 🕒 이 사진의 기록 — 어떤 모델이 분석했는지(model 필수)와 함께 붙은 AI 태그를 남깁니다
        hist_pid, _ = _photo_ref(conn, sha256, photo_id)
        if hist_pid:
            detail = "설명·태그 갱신"
            if tags:
                detail += f" · 태그 {len(tags)}개"
            caption = str(result.get("caption") or "").strip()
            if caption:
                detail += " · " + (caption[:60] + ("…" if len(caption) > 60 else ""))
            pix.record_photo_history(conn, hist_pid, "ai_analyzed", actor="AI", model=model, detail=detail)
            if tags:
                pix.record_photo_history(conn, hist_pid, "auto_tagged", actor="AI", model=model,
                                         detail=" ".join(f"#{t}" for t in tags[:10]))
    conn.commit()


def _photo_ref(conn, sha256, photo_id=None):
    """자동 처리 기록에 남길 (photo_id, 표시할 경로). 다른 기록과 같이 '매체:상대경로' 로 적고, 없으면 '사진 #id'."""
    row = conn.execute("SELECT id FROM photos WHERE id = ?", (photo_id,)).fetchone() if photo_id else None
    if row is None:
        row = conn.execute("SELECT id FROM photos WHERE sha256 = ? ORDER BY id LIMIT 1", (sha256,)).fetchone()
    pid = row["id"] if row else photo_id
    path = None
    if pid:
        got = conn.execute(
            """SELECT m.name AS media, f.rel_path FROM photo_files f JOIN media m ON m.id = f.media_id
               WHERE f.photo_id = ? AND f.missing = 0 ORDER BY f.id LIMIT 1""", (pid,)).fetchone()
        path = f"{got['media']}:{got['rel_path']}" if got else None
    return pid, path or (f"사진 #{pid}" if pid else sha256[:16])


def photo_ai_info(conn, sha256):
    """대시보드 상세용: {"caption", "text", "model", "analyzed_at", "error", "hints", "comment", "location", "locked", "tags"} 또는 None."""
    row = conn.execute("SELECT * FROM photo_ai WHERE sha256 = ?", (sha256,)).fetchone()
    tags = [r[0] for r in conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ? ORDER BY rowid", (sha256,))]
    if row is None and not tags:
        return None
    return {
        "caption": row["caption"] if row else None,
        "text": row["text_in_image"] if row else None,
        "model": row["model"] if row else None,
        "analyzed_at": row["analyzed_at"] if row else None,
        "error": row["error"] if row else None,
        "hints": (row["hints"] if row and "hints" in row.keys() else None),
        "comment": row["comment"] if row else None,
        "location": row["location"] if row else None,
        "locked": bool(row["locked"]) if row is not None and "locked" in row.keys() else False,
        "tags": tags,
    }


def _prepare_analyze_job(conn, cfg, photo_id, src, model, comment=None):
    """메인 스레드 전용: 사진 한 장 분석에 필요한 DB 정보(sha256·회전·길이·참고 정보)를 읽어 job dict 로 만듭니다."""
    row = conn.execute(f"SELECT p.sha256, p.duration, p.media_type, {_ROTATION_SQL} AS rotation FROM photos p WHERE p.id = ?",
                       (photo_id,)).fetchone()
    sha = row["sha256"]
    previous = photo_ai_info(conn, sha) or {}
    if comment is None:
        comment = previous.get("comment")
    comment = (comment or "").strip()[:MAX_COMMENT_LEN]
    want_location = model == GEMINI or bool(comment)
    hints = photo_hints(conn, photo_id, with_gps=want_location) if cfg.get("use_hints", True) else []
    return {"photo_id": photo_id, "sha256": sha, "src": src, "rotation": int(row["rotation"] or 0),
            "duration": row["duration"], "media_type": row["media_type"],
            "previous": previous, "comment": comment, "want_location": want_location, "hints": hints}


def _analyze_job_remote(cfg, model, job):
    """워커 스레드: Pi 이미지 준비(리사이즈)와 원격 LLM 요청만 합니다. SQLite·파일 기록은 건드리지 않습니다."""
    max_side = int(cfg["gemini_max_side" if model == GEMINI else "max_side"])
    is_video = Path(job["src"]).suffix.lower() in pix.VIDEO_EXTENSIONS or job.get("media_type") == "video"
    duration = job.get("duration")
    if is_video and not duration:
        duration = pix.video_duration(job["src"])
    collage = False
    try:
        if is_video:
            jpeg = prepare_image(job["src"], max_side, job["rotation"], duration=duration)
            try:
                collage = bool(duration and float(duration) > pix.VIDEO_COLLAGE_MIN_DURATION)
            except (TypeError, ValueError):
                collage = False
        else:
            jpeg = prepare_image(job["src"], max_side, job["rotation"])
    except Exception as exc:
        raise ImagePrepareError(f"이미지를 읽지 못했습니다: {type(exc).__name__}: {exc}")
    if collage:
        result = analyze_bytes(cfg, model, jpeg, job["hints"], job["comment"], job["previous"],
                               job["want_location"], ref=f"photo:{job['photo_id']}", video_collage=True)
    else:
        result = analyze_bytes(cfg, model, jpeg, job["hints"], job["comment"], job["previous"],
                               job["want_location"], ref=f"photo:{job['photo_id']}")
    result.update(hints=job["hints"], comment=job["comment"])
    return result


def _record_analyze_failure(conn, model, job, exc):
    """메인 스레드: 분석 실패를 DB 에 기록합니다. fatal(서버·설정 문제)은 사진 탓이 아니니 남기지 않습니다."""
    if isinstance(exc, ImagePrepareError) or not getattr(exc, "fatal", False):
        save_result(conn, job["sha256"], model, error=str(exc), photo_id=job["photo_id"])


def _save_analyze_success(conn, cfg, job, result):
    """메인 스레드: AI 생성 태그·포켓몬고 태그를 보탬하고 분석 결과를 DB 에 저장합니다."""
    # EXIF Software·XMP 에 AI 생성 도구 이름이 남아 있으면 모델이 빠뜨려도 'AI생성' 태그를 넣습니다
    result["tags"] = with_ai_tag(result["tags"], ai_generated_evidence(conn, job["photo_id"]), cfg["max_tags"])
    # 파일 이름·폴더 경로나 모델 결과에 포켓몬고 흔적이 있으면 '포켓몬고' 태그를 넣습니다 (모델이 빠뜨려도)
    evidence = pix.pokemon_go_evidence_for_photo(
        conn, job["sha256"], photo_id=job["photo_id"],
        extra_texts=[result.get("caption"), result.get("text"), result.get("raw")],
        extra_tags=result["tags"], include_db_ai=False)
    result["tags"] = pix.with_pokemon_go_tag(result["tags"], evidence, cfg["max_tags"])
    save_result(conn, job["sha256"], result["model"], result, photo_id=job["photo_id"])
    return result


def analyze_photo(conn, cfg, photo_id, src, model, comment=None):
    """사진 하나를 분석해 기록하고 결과 dict 를 돌려줍니다. 실패하면 기록 후 LLMError 를 다시 올립니다.
    comment: 사용자 의견. None 이면 전에 준 의견을 다시 쓰고(--redo 로 한꺼번에 다시 분석할 때), 빈 글자면 의견 없이 분석합니다."""
    job = _prepare_analyze_job(conn, cfg, photo_id, src, model, comment)
    try:
        result = _analyze_job_remote(cfg, model, job)
    except LLMError as exc:
        _record_analyze_failure(conn, model, job, exc)
        raise
    return _save_analyze_success(conn, cfg, job, result)


_ROTATION_SQL = "COALESCE((SELECT fl.rotation FROM photo_flags fl WHERE fl.sha256 = p.sha256), 0)"


# ---------------------------------------------------------------- 명령

def acquire_ai_lock():
    """분석이 동시에 두 번 돌지 않게 (사진 스캔과는 따로 잠급니다)."""
    AI_LOCK.parent.mkdir(parents=True, exist_ok=True)
    fh = open(AI_LOCK, "a+")
    try:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        return fh
    except OSError:
        fh.close()
        return None
    return fh


def set_current(photo_id):
    """지금 분석하는 사진을 적어 둡니다. 화면 표시용이라 적지 못해도 분석은 계속합니다."""
    tmp = AI_CURRENT.with_name(AI_CURRENT.name + ".tmp")
    try:
        tmp.write_text(str(photo_id))
        os.replace(tmp, AI_CURRENT)
    except OSError:
        pass


def current_photo():
    """지금 분석하는 사진 id. 분석이 멈춘 뒤에도 마지막 값이 남으므로 AI_LOCK 이 잡혀 있을 때만 믿을 수 있습니다."""
    try:
        return int(AI_CURRENT.read_text())
    except (OSError, ValueError):
        return None


def cmd_models(cfg):
    for m in list_models(cfg):
        state = "올라가 있음" if m.get("loaded") else "내려가 있음"
        print(f"{m.get('id'):<40} {m.get('kind', '?'):<8} {state}")


RECONNECT_WAIT = 60      # 초
RECONNECT_TRIES = 30     # 30분 동안 연결이 안 되면 멈춤


def _retry_on_disconnect(call):
    """LLM Dashboard 연결이 끊기면 1분 간격으로 30분까지 기다렸다 같은 요청을 다시 합니다."""
    for attempt in range(RECONNECT_TRIES + 1):
        try:
            return call()
        except LLMError as exc:
            if not exc.retry or attempt == RECONNECT_TRIES:
                raise
            if attempt == 0:
                print(f"[!] {exc} — {RECONNECT_WAIT}초마다 다시 시도합니다 (최대 {RECONNECT_TRIES * RECONNECT_WAIT // 60}분)", flush=True)
            time.sleep(RECONNECT_WAIT)
    raise AssertionError("unreachable")


def _analyze_with_reconnect(conn, cfg, photo_id, src, model):
    """LLM Dashboard 연결이 끊기면 1분 간격으로 30분까지 기다렸다 같은 사진을 다시 분석합니다."""
    return _retry_on_disconnect(lambda: analyze_photo(conn, cfg, photo_id, src, model))


def start_background():
    """분석을 백그라운드로 띄웁니다. 설치된 서비스(myagent-photo-ai)가 있으면 그것을, 없으면 임시 서비스로."""
    try:
        r = subprocess.run(["systemctl", "--user", "start", "--no-block", "myagent-photo-ai.service"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return "systemd"
    except (OSError, subprocess.SubprocessError):
        pass
    return pix.run_background("myagent-photo-ai-once", AI_LOG, [sys.executable, "-u", str(Path(__file__).resolve()), "analyze"])


def todo(conn, cfg, args=None):
    """분석할 사진 id 목록 (좋아요한 것, 최근 찍은 것부터). 실패한 사진은 하루가 지나면 다시 시도합니다.
    수동 교정으로 잠긴 사진(photo_ai.locked = 1)은 --redo·--rehint 여도 언제나 빠집니다."""
    where = ["p.error IS NULL", "EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)",
             # 🔒 수동 교정으로 잠긴 사진은 다시 분석하지 않습니다 (--redo·--rehint 포함)
             "NOT EXISTS (SELECT 1 FROM photo_ai a WHERE a.sha256 = p.sha256 AND COALESCE(a.locked, 0) = 1)"]
    if getattr(args, "rehint", False):
        # 참고 정보 없이 분석한 사진 중 지금은 참고 정보가 있는 것만 (폴더·파일 이름, 사람이 쓴 설명 등)
        where.append("EXISTS (SELECT 1 FROM photo_ai a WHERE a.sha256 = p.sha256 AND a.caption IS NOT NULL AND a.hints IS NULL)")
    elif not getattr(args, "redo", False):
        recent = "" if getattr(args, "retry_errors", False) else \
            f" OR datetime(a.analyzed_at) >= datetime('now', '-{RETRY_ERRORS_AFTER_DAYS} day')"
        where.append(f"NOT EXISTS (SELECT 1 FROM photo_ai a WHERE a.sha256 = p.sha256 AND (a.caption IS NOT NULL{recent}))")
    if getattr(args, "type", None):
        where.append(f"COALESCE(p.media_type, 'image') = '{args.type}'")
    if cfg["skip_sensitive"]:
        where.append("NOT EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 AND fl.sensitive = 1)")
    liked = "EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 AND fl.liked = 1)"
    rows = conn.execute(f"SELECT p.id FROM photos p WHERE {' AND '.join(where)} "
                        f"ORDER BY {liked} DESC, p.taken_at IS NULL, p.taken_at DESC, p.id DESC").fetchall()
    if getattr(args, "rehint", False):
        rows = [r for r in rows if photo_hints(conn, r["id"])]
    return rows


def _running_under_test_runner():
    """단위 테스트(unittest/pytest) 안에서는 자동 출근 요청을 보내지 않습니다."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    main_mod = sys.modules.get("__main__")
    spec = getattr(main_mod, "__spec__", None)
    if str(getattr(spec, "name", "") or "").split(".")[0] in ("unittest", "pytest"):
        return True
    main_file = os.path.basename(getattr(main_mod, "__file__", "") or "")
    if main_file.startswith("test_") or main_file.endswith("_test.py") or main_file in ("pytest", "py.test"):
        return True
    return False


def face_auto_scan_enabled():
    """Pixel 분석 뒤 Face 자동 출근을 부를지. DASHBOARD_FACE_AUTO_SCAN=0 이거나 단위 테스트 실행 중이면 꺼짐."""
    raw = str(os.environ.get(FACE_AUTO_SCAN_ENV, "1") or "1").strip().lower()
    if raw in ("0", "false", "off", "no"):
        return False
    if _running_under_test_runner():
        return False
    return True


def handoff_person_photos_to_face(stats, finished=True, dashboard_url=None, timeout=FACE_AUTO_HANDOFF_TIMEOUT):
    """Pixel 이 분석을 깨끗이 마쳤고 사람 사진이 하나 이상 있으면 대시보드의 Face 자동 출근을 부릅니다.

    - 사람이 안 찍힌 사진만 분석했거나 중간에 멈췄으면 부르지 않습니다.
    - 대시보드(127.0.0.1:5000)가 꺼져 있거나 응답하지 않아도 예외 없이 조용히 넘어갑니다 (분석 결과는 이미 저장됨).
    - DASHBOARD_FACE_AUTO_SCAN=0 이거나 단위 테스트 실행 중이면 요청하지 않습니다.
    돌려줌: {"requested": bool, "ok": bool, "reason": str, ...}
    """
    stats = stats if isinstance(stats, dict) else {}
    done = int(stats.get("done") or 0)
    person_ids = [int(x) for x in (stats.get("person_ids") or []) if isinstance(x, int) and not isinstance(x, bool)]
    if not finished:
        return {"requested": False, "ok": False, "reason": "not_finished"}
    if done <= 0 or not person_ids:
        return {"requested": False, "ok": False, "reason": "no_person_photos"}
    if not face_auto_scan_enabled():
        return {"requested": False, "ok": False, "reason": "disabled"}
    base = str(dashboard_url or os.environ.get(DASHBOARD_LOCAL_URL_ENV, "") or DEFAULT_DASHBOARD_URL).strip().rstrip("/")
    url = base + FACE_AUTO_HANDOFF_PATH
    payload = json.dumps({"source": "pixel", "processed": done, "person_count": len(person_ids),
                          "photo_ids": person_ids[-5:]}).encode("utf-8")
    try:
        import urllib.request
        req = urllib.request.Request(url, data=payload, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            body = resp.read(4096).decode("utf-8", "replace")
        try:
            data = json.loads(body) if body else {}
        except ValueError:
            data = {}
        result = {"requested": True, "ok": 200 <= int(status) < 300, "status": int(status), "response": data}
        print(f"[*] 사람 사진 {len(person_ids)}장 → Face 자동 출근 요청 "
              f"({result['response'].get('reason') or status})", flush=True)
        return result
    except Exception as exc:   # 대시보드가 꺼져 있어도 분석 결과는 그대로 둡니다
        print(f"[i] Face 자동 출근 요청을 건너뜀: {type(exc).__name__}", flush=True)
        return {"requested": True, "ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def cmd_analyze(conn, cfg, pcfg, args):
    """목록을 다 분석하면 그사이 새로 스캔된 사진이 있는지 다시 보고, 있으면 이어서 합니다.
    분석이 끝나면 사람 사진이 있는 경우 Face(인물 라벨링)에게 넘겨 자동 얼굴 스캔을 부릅니다."""
    if staff_hold.held("pixel") or disk_detach.active():   # PC 를 깨우기 전에 확인합니다
        print("[i] Pixel 이 쉬는 중이거나 디스크 분리 준비 중이라 분석하지 않습니다", flush=True)
        return
    model = pick_model(cfg, args.model)
    tried = set()
    stats = {"done": 0, "person_ids": []}
    finished = True
    while True:
        rows = [r for r in todo(conn, cfg, args) if r["id"] not in tried]
        if args.limit:
            rows = rows[:args.limit]
        if not rows and tried:
            break
        tried.update(r["id"] for r in rows)
        finished = _analyze_rows(conn, cfg, pcfg, args, model, rows, stats=stats)
        if not finished or args.limit or not rows:
            break
    handoff_person_photos_to_face(stats, finished=finished)


def resolve_concurrency(cfg, args=None, model=None):
    """한 번에 처리할 사진 수. 우선순위: args.concurrency(--concurrency) → cfg['concurrency'] → 자동.
    Gemini(model == GEMINI)는 rate limit 에 민감해 항상 1(GEMINI_CONCURRENCY),
    로컬 LLM Dashboard(base_url 있음)일 때만 기본 2(DEFAULT_CONCURRENCY)입니다. 1 이면 예전처럼 직렬."""
    if model == GEMINI:
        return GEMINI_CONCURRENCY
    raw = getattr(args, "concurrency", None) if args is not None else None
    if raw is None:
        raw = (cfg or {}).get("concurrency")
    if raw is None or str(raw).strip() == "":
        base = str((cfg or {}).get("base_url") or "").strip()
        return DEFAULT_CONCURRENCY if base else 1
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_CONCURRENCY
    return max(1, min(value, MAX_CONCURRENCY))


def _analyze_rows(conn, cfg, pcfg, args, model, rows, stats=None):
    """rows 를 분석합니다. 중간에 멈췄으면 False.
    stats(dict)가 주어지면 done·person_ids(사람 사진 id)를 그 안에 쌓습니다.
    동시 분석 수(resolve_concurrency)가 1 이면 예전처럼 한 장씩(_analyze_rows_serial),
    2 이상이면 이미지 준비·원격 요청을 병렬로 미리 해 두되(_analyze_rows_parallel)
    SQLite 쓰기·stats·person_ids 획득은 메인 스레드에서만 합니다."""
    concurrency = resolve_concurrency(cfg, args, model)
    if concurrency <= 1:
        return _analyze_rows_serial(conn, cfg, pcfg, args, model, rows, stats=stats)
    return _analyze_rows_parallel(conn, cfg, pcfg, args, model, rows, stats=stats, concurrency=concurrency)


HELD_MESSAGE = "[i] 사무실에서 쉬게 해서 멈춥니다. 남은 사진은 다음에 이어서 합니다"


def _analyze_rows_serial(conn, cfg, pcfg, args, model, rows, stats=None):
    """예전과 같은 한 장씩 직렬 분석 (concurrency=1)."""
    print(f"[*] 모델 {model} 로 {len(rows)}장 분석 ({cfg['base_url']})", flush=True)
    roots = pix._connected_roots(pcfg)
    done = failed = no_source = streak = 0
    finished = True
    t0 = time.time()
    for n, r in enumerate(rows, 1):
        if staff_hold.held("pixel") or disk_detach.active():
            print(HELD_MESSAGE, flush=True)
            finished = False
            break
        src = pix._find_source(conn, roots, r["id"])
        if src is None:
            no_source += 1
            continue
        set_current(r["id"])
        try:
            res = _analyze_with_reconnect(conn, cfg, r["id"], src, model)
            done += 1
            streak = 0
            if stats is not None:
                stats["done"] = int(stats.get("done") or 0) + 1
                if (res.get("has_person") is True or _has_person_tag(res.get("tags"))
                        or _caption_has_person(res.get("caption"))):
                    stats.setdefault("person_ids", []).append(r["id"])
            if args.verbose:
                print(f"[+] {r['id']}: {res['caption']} [{', '.join(res['tags'])}]", flush=True)
        except LLMError as exc:
            if exc.fatal:
                print(f"[!] 중단: {exc}")
                finished = False
                break
            failed += 1
            streak += 1
            print(f"[!] {r['id']} ({src.name}): {exc}", flush=True)
            if streak >= STOP_AFTER_CONSECUTIVE_FAILURES:
                print(f"[!] {streak}장 연속 실패해 중단합니다. 모델·서버 상태를 확인하세요.")
                finished = False
                break
        if n % 20 == 0:
            el = time.time() - t0
            left = (len(rows) - n) * el / n
            print(f"[*] {n}/{len(rows)} ({el / n:.1f}초/장, 남은 시간 약 {left / 3600:.1f}시간) "
                  f"완료 {done}, 실패 {failed}, 매체 없음 {no_source}", flush=True)
    print(f"[+] 분석 끝 ({time.time() - t0:.0f}초): 완료 {done}, 실패 {failed}, 매체 없음 {no_source}", flush=True)
    return finished


def _analyze_rows_parallel(conn, cfg, pcfg, args, model, rows, stats=None, concurrency=DEFAULT_CONCURRENCY):
    """이미지 준비(Pi)·원격 LLM 요청을 프리페치로 병렬 실행합니다 (기본 동시 2).

    - 워커 스레드는 _prepare_analyze_job 으로 미리 읽어 둔 job 만 받아 prepare_image + analyze_bytes 하고,
      SQLite 쓰기(_save_analyze_success·_record_analyze_failure)는 메인 스레드에서만 합니다.
    - 결과는 제출 순서대로 메인 스레드에서 처리해 stats·person_ids 순서와 로그가 직렬과 같게 유지됩니다.
    - fatal 오류나 연속 실패(STOP_AFTER_CONSECUTIVE_FAILURES)면 새 제출을 멈추고 아직 시작하지 않은 대기를 취소합니다.
    """
    print(f"[*] 모델 {model} 로 {len(rows)}장 분석 ({cfg['base_url']}, 동시 {concurrency})", flush=True)
    roots = pix._connected_roots(pcfg)
    done = failed = no_source = streak = 0
    finished = True
    t0 = time.time()
    verbose = bool(getattr(args, "verbose", False))

    def worker(job):
        # 워커 스레드: DB 접근 없는 원격 요청만. 연결이 끊기면 기다렸다 다시 시도합니다.
        return _retry_on_disconnect(lambda: _analyze_job_remote(cfg, model, job))

    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="photo-ai") as pool:
        pending = deque()   # (row, job, future)
        next_pos = 0
        processed = 0
        stop = False
        while True:
            # 창(concurrency)만큼 미리 준비·요청을 제출해 다음 사진을 겹쳐 처리합니다
            while not stop and len(pending) < concurrency and next_pos < len(rows):
                if staff_hold.held("pixel") or disk_detach.active():   # 새로 시작하지 않고, 이미 보낸 것은 끝까지 받아 저장합니다
                    print(HELD_MESSAGE, flush=True)
                    finished = False
                    next_pos = len(rows)
                    break
                r = rows[next_pos]
                next_pos += 1
                src = pix._find_source(conn, roots, r["id"])
                if src is None:
                    no_source += 1
                    continue
                job = _prepare_analyze_job(conn, cfg, r["id"], src, model)
                set_current(r["id"])
                pending.append((r, job, pool.submit(worker, job)))
            if not pending:
                break
            r, job, fut = pending.popleft()
            processed += 1
            try:
                result = fut.result()
            except LLMError as exc:
                if exc.fatal:
                    print(f"[!] 중단: {exc}")
                    finished = False
                    stop = True
                    break
                failed += 1
                streak += 1
                _record_analyze_failure(conn, model, job, exc)
                print(f"[!] {r['id']} ({job['src'].name}): {exc}", flush=True)
                if streak >= STOP_AFTER_CONSECUTIVE_FAILURES:
                    print(f"[!] {streak}장 연속 실패해 중단합니다. 모델·서버 상태를 확인하세요.")
                    finished = False
                    stop = True
                    break
            else:
                _save_analyze_success(conn, cfg, job, result)
                done += 1
                streak = 0
                if stats is not None:
                    stats["done"] = int(stats.get("done") or 0) + 1
                    if (result.get("has_person") is True or _has_person_tag(result.get("tags"))
                            or _caption_has_person(result.get("caption"))):
                        stats.setdefault("person_ids", []).append(r["id"])
                if verbose:
                    print(f"[+] {r['id']}: {result['caption']} [{', '.join(result['tags'])}]", flush=True)
            if processed % 20 == 0:
                el = time.time() - t0
                left = (len(rows) - processed) * el / processed
                print(f"[*] {processed}/{len(rows)} ({el / processed:.1f}초/장, 남은 시간 약 {left / 3600:.1f}시간) "
                      f"완료 {done}, 실패 {failed}, 매체 없음 {no_source}", flush=True)
        if stop:
            # 새 작업 제출 중단: 아직 시작하지 않은 대기는 취소하고, 이미 도는 것만 마저 정리합니다
            for _, _, f in pending:
                f.cancel()
            pending.clear()
    print(f"[+] 분석 끝 ({time.time() - t0:.0f}초): 완료 {done}, 실패 {failed}, 매체 없음 {no_source}", flush=True)
    return finished


def cmd_one(conn, cfg, pcfg, photo_id, model_override):
    model = pick_model(cfg, model_override)
    src = pix._find_source(conn, pix._connected_roots(pcfg), photo_id)
    if src is None:
        print("[!] 연결된 매체에서 원본을 찾지 못했습니다.")
        return 1
    t0 = time.time()
    res = analyze_photo(conn, cfg, photo_id, src, model)
    print("참고 정보:\n" + ("\n".join(f"  {h}" for h in res.get("hints") or []) or "  (없음)"))
    print(f"파일: {src}\n모델: {model} ({time.time() - t0:.1f}초)\n설명: {res['caption']}\n"
          f"키워드: {', '.join(res['tags'])}\n글자: {res['text'] or '-'}")
    return 0


def cmd_stats(conn):
    live = "EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0) AND p.error IS NULL"
    total = conn.execute(f"SELECT COUNT(*) FROM photos p WHERE {live}").fetchone()[0]
    ok = conn.execute(f"SELECT COUNT(*) FROM photos p JOIN photo_ai a ON a.sha256 = p.sha256 "
                      f"WHERE {live} AND a.caption IS NOT NULL").fetchone()[0]
    err = conn.execute(f"SELECT COUNT(*) FROM photos p JOIN photo_ai a ON a.sha256 = p.sha256 "
                       f"WHERE {live} AND a.caption IS NULL").fetchone()[0]
    tags = conn.execute("SELECT COUNT(DISTINCT tag) FROM photo_tags").fetchone()[0]
    print(f"분석 완료 {ok:,} / {total:,}장 ({ok / max(total, 1) * 100:.1f}%), 실패 {err:,}, 키워드 종류 {tags:,}")
    for model, n in conn.execute("SELECT model, COUNT(*) FROM photo_ai WHERE caption IS NOT NULL GROUP BY model ORDER BY 2 DESC"):
        print(f"  모델 {model}: {n:,}장")


def cmd_retag(conn, cfg):
    """저장해 둔 모델 응답(raw)에서 키워드를 지금 규칙(같은 뜻 합치기·흔한 단어 빼기)으로 다시 만듭니다. 모델은 부르지 않습니다.
    수동 교정으로 잠긴 행(photo_ai.locked = 1)의 AI 태그는 건드리지 않습니다."""
    rows = conn.execute("SELECT sha256, raw FROM photo_ai WHERE caption IS NOT NULL AND raw IS NOT NULL "
                        "AND COALESCE(locked, 0) = 0").fetchall()
    before = conn.execute("SELECT COUNT(DISTINCT tag) FROM photo_tags WHERE source = 'ai'").fetchone()[0]
    changed = 0
    for r in rows:
        parsed = _extract_json(r["raw"])
        if not isinstance(parsed, dict):
            continue
        new = tags_from_parsed(parsed, cfg["max_tags"])
        pid = conn.execute("SELECT id FROM photos WHERE sha256 = ? ORDER BY id LIMIT 1", (r["sha256"],)).fetchone()
        if pid:     # EXIF 에 AI 생성 도구 이름이 있으면 'AI생성' 태그를 다시 넣습니다
            new = with_ai_tag(new, ai_generated_evidence(conn, pid["id"]), cfg["max_tags"])
        # 파일 경로나 저장된 응답(설명·사진 속 글자·태그)에 포켓몬고 흔적이 있으면 '포켓몬고' 태그를 유지합니다
        evidence = pix.pokemon_go_evidence_for_photo(
            conn, r["sha256"], photo_id=pid["id"] if pid else None, extra_texts=[r["raw"]], extra_tags=new)
        new = pix.with_pokemon_go_tag(new, evidence, cfg["max_tags"])
        old = [t[0] for t in conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'ai' ORDER BY rowid",
                                          (r["sha256"],))]
        if new != old:
            conn.execute("DELETE FROM photo_tags WHERE sha256 = ? AND source = 'ai'", (r["sha256"],))
            conn.executemany("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(r["sha256"], pst.normalize_tag(t)) for t in new if pst.normalize_tag(t)])
            changed += 1
    conn.commit()
    after = conn.execute("SELECT COUNT(DISTINCT tag) FROM photo_tags WHERE source = 'ai'").fetchone()[0]
    print(f"[+] {len(rows)}장 중 {changed}장의 키워드를 다시 정리했습니다 (키워드 종류 {before} → {after})")


def cmd_tags(conn, limit):
    for r in conn.execute("SELECT tag, COUNT(*) AS c FROM photo_tags GROUP BY tag ORDER BY c DESC, tag LIMIT ?", (limit,)):
        print(f"{r['c']:>7,}  {r['tag']}")


# ---------------------------------------------------------------- 사람이 안 찍힌 사진의 민감 해제 추천 · 복구

SAMPLE_LIMIT = 20       # 화면·로그에 보여 줄 예
UNMARK_APPROVE_ACTION = "manual_approve_unmark_sensitive"


def _tags_by_sha(conn, shas, source=None):
    """여러 사진의 키워드를 {sha256: [tag, ...]} 로. source 를 주면 ai·user 중 그것만."""
    out = {}
    shas = list(shas)
    for i in range(0, len(shas), pix.UNMARK_CHUNK):
        chunk = shas[i:i + pix.UNMARK_CHUNK]
        sql = (f"SELECT sha256, tag FROM photo_tags WHERE sha256 IN ({','.join('?' * len(chunk))})"
               + (" AND source = ?" if source else "") + " ORDER BY rowid")
        for r in conn.execute(sql, (*chunk, source) if source else tuple(chunk)):
            out.setdefault(r["sha256"], []).append(r["tag"])
    return out


def non_people_sensitive(conn):
    """민감 표시(photo_flags.sensitive = 1)가 붙었지만 AI 분석이 끝났고 사람도 나체도 아닌 사진의 sha256 목록.
    분석이 없거나 실패한 사진, 모델이 나체라고 답한 사진(sensitive=true), 그리고 아래 중 하나라도
    해당하면 사람 사진으로 보아 뺍니다:
      - 키워드(ai·user 모두)에 사람 관련 낱말 (PERSON_TAGS — 셀카·커플·웨딩·아내·친구들 …)
      - 모델 원본 응답(raw)의 has_person == true · people 이 비어 있지 않음 · category 에 '인물'
      - 사진 설명(caption)에 사람을 가리키는 낱말 (남자·아이·엄마·뒷모습·웃고 있 …)
    결과는 sha256 오름차순입니다. '유지(추천 제외)'로 뺀 것은 unmark_candidates() 에서 거릅니다."""
    rows = conn.execute(
        """SELECT a.sha256, a.raw, a.caption FROM photo_ai a JOIN photo_flags fl ON fl.sha256 = a.sha256
           WHERE fl.sensitive = 1 AND a.error IS NULL AND a.caption IS NOT NULL
           ORDER BY a.sha256""").fetchall()
    tags = _tags_by_sha(conn, [r["sha256"] for r in rows])
    out = []
    for r in rows:
        sha = r["sha256"]
        if _has_person_tag(tags.get(sha)):
            continue
        parsed = _extract_json(r["raw"]) if r["raw"] else None
        if isinstance(parsed, dict) and (_parsed_sensitive(parsed.get("sensitive")) or _raw_has_person(parsed)):
            continue
        if _caption_has_person(r["caption"]):
            continue
        out.append(sha)
    return out


def dismissed_review_shas(conn):
    """'유지(추천 제외)'로 표시해 둔 사진의 sha256 집합. 예전 DB(테이블 없음)면 빈 집합."""
    try:
        return {r[0] for r in conn.execute("SELECT sha256 FROM sensitive_review_dismissed")}
    except sqlite3.OperationalError:
        return set()


def unmark_candidates(conn):
    """관리자 승인을 기다리는 민감 해제 추천 sha256: 비인물 민감 사진 중 '유지(추천 제외)'를 뺀 목록."""
    dismissed = dismissed_review_shas(conn)
    return [s for s in non_people_sensitive(conn) if s not in dismissed]


def _photo_cards(conn, shas):
    """sha256 목록 → 화면에 보여 줄 사진 정보 목록 (순서 유지).
    항목: {sha256, photo_id, path, caption, taken_at, ai_tags, user_tags, tags}"""
    out = []
    for sha in shas:
        row = conn.execute(
            """SELECT p.id AS photo_id, p.taken_at AS taken_at, a.caption AS caption
                 FROM photos p LEFT JOIN photo_ai a ON a.sha256 = p.sha256
                WHERE p.sha256 = ? ORDER BY p.id LIMIT 1""", (sha,)).fetchone()
        path = None
        if row is not None:
            f = conn.execute(
                """SELECT m.name AS media, f.rel_path AS rel_path FROM photo_files f JOIN media m ON m.id = f.media_id
                    WHERE f.photo_id = ? AND f.missing = 0 ORDER BY f.id LIMIT 1""", (row["photo_id"],)).fetchone()
            if f is not None:
                path = f"{f['media']}:{f['rel_path']}"
        ai_tags = [r[0] for r in conn.execute(
            "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'ai' ORDER BY rowid", (sha,))]
        user_tags = [r[0] for r in conn.execute(
            "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'user' ORDER BY rowid", (sha,))]
        out.append({
            "sha256": sha,
            "photo_id": row["photo_id"] if row is not None else None,
            "path": path,
            "caption": row["caption"] if row is not None else None,
            "taken_at": row["taken_at"] if row is not None else None,
            "ai_tags": ai_tags,
            "user_tags": user_tags,
            "tags": user_tags + ai_tags,
        })
    return out


def unmark_candidate_photos(conn, limit=50, offset=0):
    """민감 해제 추천 화면용 목록: {"total", "limit", "offset", "items": [사진 정보...]}
    limit=0 이면 자르지 않습니다."""
    shas = unmark_candidates(conn)
    total = len(shas)
    offset = max(0, int(offset or 0))
    limit = max(0, int(limit or 0))
    page = shas[offset:] if not limit else shas[offset: offset + limit]
    items = [c for c in _photo_cards(conn, page) if c["photo_id"] is not None]
    return {"total": total, "limit": limit, "offset": offset, "items": items}


def dismissed_auto_unmarked_shas(conn):
    """자동 해제 복구 목록에서 '검토 완료(목록에서 빼기)'로 뺀 사진의 sha256 집합.
    예전 DB(auto_unmarked_dismissed 테이블 없음)면 빈 집합."""
    try:
        return {r[0] for r in conn.execute("SELECT sha256 FROM auto_unmarked_dismissed")}
    except sqlite3.OperationalError:
        return set()


def auto_unmarked_photos(conn):
    """photo_auto_log 에 auto_unmark_sensitive(예전 자동 민감 해제) 기록이 있고 지금은 풀린 상태
    (photo_flags.sensitive != 1 또는 표시 행 없음)인 사진 목록. 최근에 풀린 순.
    '검토 완료(목록에서 빼기)'로 auto_unmarked_dismissed 에 남긴 사진은 뺍니다.
    항목: _photo_cards 와 같은 정보 + {logged_at, detail}. photos 에서 지워진 사진은 뺍니다."""
    rows = conn.execute(
        """SELECT l.sha256 AS sha256, l.created_at AS logged_at, l.detail AS detail
             FROM photo_auto_log l
             JOIN (SELECT MAX(id) AS max_id FROM photo_auto_log
                    WHERE action = 'auto_unmark_sensitive' AND sha256 IS NOT NULL AND sha256 != ''
                    GROUP BY sha256) m ON m.max_id = l.id
            WHERE NOT EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = l.sha256 AND fl.sensitive = 1)
            ORDER BY l.id DESC""").fetchall()
    dismissed = dismissed_auto_unmarked_shas(conn)
    rows = [r for r in rows if r["sha256"] not in dismissed]
    by_sha = {c["sha256"]: c for c in _photo_cards(conn, [r["sha256"] for r in rows])}
    out = []
    for r in rows:
        c = by_sha.get(r["sha256"])
        if not c or c["photo_id"] is None:
            continue    # photos 에서 이미 지워진 사진은 보여 줄 것이 없습니다
        out.append(dict(c, logged_at=r["logged_at"], detail=r["detail"]))
    return out


def restore_auto_unmarked(conn, shas=None, dry_run=False):
    return pix.with_db_retry(conn, lambda: _restore_auto_unmarked(conn, shas=shas, dry_run=dry_run))


def _restore_auto_unmarked(conn, shas=None, dry_run=False):
    """예전에 자동으로 풀린 민감 표시를 다시 잠급니다 (관리자 복구).
    shas: 다시 잠글 sha256 목록. None 이면 자동 해제된 사진 모두.
    dry_run=True 면 대상만 알려 주고 DB 는 그대로 둡니다.
    돌려줌: {"dry_run", "count"(대상 수), "restored"(다시 잠근 수), "samples"}
    dry_run 이 아니면 photo_auto_log 에 restore_sensitive 로 한 장씩 남깁니다."""
    candidates = auto_unmarked_photos(conn)
    cand_shas = [c["sha256"] for c in candidates]
    if shas is None:
        targets = cand_shas
    else:
        wanted = {s.strip() for s in shas if isinstance(s, str) and s.strip()}
        targets = [s for s in cand_shas if s in wanted]
    restored = 0
    if not dry_run and targets:
        pix.mark_sensitive(conn, targets)
        entries = []
        for sha in targets:
            pid, target = _photo_ref(conn, sha)
            entries.append(("restore_sensitive", pid, sha, target,
                            "자동 민감 해제(auto_unmark_sensitive) 기록에서 복구 — 다시 민감으로 잠금"))
        pix.record_auto_log_many(conn, entries)
        conn.commit()
        restored = len(targets)
    return {"dry_run": dry_run, "count": len(targets), "restored": restored,
            "samples": _sensitive_samples(conn, targets)}


def dismiss_auto_unmarked(conn, shas):
    return pix.with_db_retry(conn, lambda: _dismiss_auto_unmarked(conn, shas))


def _dismiss_auto_unmarked(conn, shas):
    """자동 해제된 민감 사진 복구 목록에서 '검토 완료(목록에서 빼기)': 민감 표시는 풀린 상태(sensitive != 1)
    그대로 두고 복구 목록에서만 영구히 뺍니다. auto_unmarked_dismissed 에 사진 내용(sha256) 기준으로 남깁니다.
    돌려줌: {"requested", "dismissed", "skipped"}"""
    wanted = list(dict.fromkeys(
        s.strip().lower() for s in (shas or []) if isinstance(s, str) and s.strip()))
    allowed = {c["sha256"] for c in auto_unmarked_photos(conn)}
    targets = [s for s in wanted if s in allowed]
    skipped = [s for s in wanted if s not in allowed]
    if targets:
        now = pix.now_iso()
        conn.executemany(
            """INSERT INTO auto_unmarked_dismissed (sha256, dismissed_at) VALUES (?, ?)
               ON CONFLICT(sha256) DO UPDATE SET dismissed_at = excluded.dismissed_at""",
            [(s, now) for s in targets])
        conn.commit()
    return {"requested": len(wanted), "dismissed": len(targets), "skipped": skipped}


def approve_unmark_sensitive(conn, shas):
    return pix.with_db_retry(conn, lambda: _approve_unmark_sensitive(conn, shas))


def _approve_unmark_sensitive(conn, shas):
    """관리자가 명시적으로 고른 비인물 민감 사진만 잠금을 풉니다 (전체 해제 없음).
    지금 sensitive = 1 이고 비인물(사람·나체 아님) 판정인 sha256 만 풉니다. 나머지는 skipped.
    푼 사진은 photo_auto_log 에 manual_approve_unmark_sensitive 로 남깁니다.
    돌려줌: {"requested", "unmarked", "skipped": [sha...]}"""
    wanted = list(dict.fromkeys(s.strip() for s in (shas or []) if isinstance(s, str) and s.strip()))
    allowed = set(non_people_sensitive(conn))
    targets = [s for s in wanted if s in allowed]
    skipped = [s for s in wanted if s not in allowed]
    changed = 0
    if targets:
        changed = pix.unmark_sensitive(conn, targets)
        entries = []
        for sha in targets:
            pid, target = _photo_ref(conn, sha)
            entries.append((UNMARK_APPROVE_ACTION, pid, sha, target, "관리자가 비인물 사진 민감 해제를 승인"))
        pix.record_auto_log_many(conn, entries)
        for i in range(0, len(targets), pix.UNMARK_CHUNK):
            chunk = targets[i:i + pix.UNMARK_CHUNK]
            conn.execute(f"DELETE FROM sensitive_review_dismissed WHERE sha256 IN ({','.join('?' * len(chunk))})", chunk)
        conn.commit()
    return {"requested": len(wanted), "unmarked": changed, "skipped": skipped}


def dismiss_sensitive_review(conn, shas):
    return pix.with_db_retry(conn, lambda: _dismiss_sensitive_review(conn, shas))


def _dismiss_sensitive_review(conn, shas):
    """민감 해제 추천에서 '유지(추천 제외)': 잠금(sensitive = 1)은 그대로 두고 추천 목록에서만 뺍니다.
    돌려줌: {"requested", "dismissed", "skipped"}"""
    wanted = list(dict.fromkeys(s.strip() for s in (shas or []) if isinstance(s, str) and s.strip()))
    allowed = set(non_people_sensitive(conn))
    targets = [s for s in wanted if s in allowed]
    skipped = [s for s in wanted if s not in allowed]
    if targets:
        now = pix.now_iso()
        conn.executemany(
            """INSERT INTO sensitive_review_dismissed (sha256, dismissed_at) VALUES (?, ?)
               ON CONFLICT(sha256) DO UPDATE SET dismissed_at = excluded.dismissed_at""",
            [(s, now) for s in targets])
        conn.commit()
    return {"requested": len(wanted), "dismissed": len(targets), "skipped": skipped}


def _sensitive_samples(conn, shas, limit=SAMPLE_LIMIT):
    """풀 사진의 예 (id·파일 경로·AI 설명). 확인용."""
    out = []
    for sha in shas[:limit]:
        row = conn.execute(
            """SELECT p.id AS id, a.caption AS caption,
                      (SELECT f.rel_path FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0
                       ORDER BY f.id LIMIT 1) AS path
               FROM photos p LEFT JOIN photo_ai a ON a.sha256 = p.sha256
               WHERE p.sha256 = ? ORDER BY p.id LIMIT 1""", (sha,)).fetchone()
        out.append({"sha256": sha, "photo_id": row["id"] if row else None,
                    "path": row["path"] if row else None, "caption": row["caption"] if row else None})
    return out


def unmark_non_people_sensitive(conn, dry_run=True):
    return pix.with_db_retry(conn, lambda: _unmark_non_people_sensitive(conn, dry_run=dry_run))


def _unmark_non_people_sensitive(conn, dry_run=True):
    """사람이 안 찍힌 민감 사진의 민감 표시를 CLI 에서 한꺼번에 풉니다 (관리자가 직접 실행하는 승인 작업).
    dry_run=True(기본)면 대상만 알려 주고 DB 는 그대로 둡니다 — 실제로 풀려면 --apply 를 줘야 합니다.
    {"dry_run", "count"(풀 대상 수), "unmarked"(실제로 푼 수), "samples"(예: id·경로·설명)} 을 돌려줍니다.
    dry_run 이 아니면 푼 사진을 photo_auto_log 에 manual_approve_unmark_sensitive 로 한 장씩 남깁니다."""
    targets = non_people_sensitive(conn)
    changed = 0
    if not dry_run and targets:
        changed = pix.unmark_sensitive(conn, targets)
        entries = []
        for sha in targets:
            pid, target = _photo_ref(conn, sha)
            entries.append((UNMARK_APPROVE_ACTION, pid, sha, target, "관리자가 CLI 에서 비인물 민감 해제를 승인 (일괄)"))
        pix.record_auto_log_many(conn, entries)   # 아래 커밋에 함께 들어감
        conn.commit()
    return {"dry_run": dry_run, "count": len(targets), "unmarked": changed,
            "samples": _sensitive_samples(conn, targets)}


def cmd_unmark_non_people(conn, apply):
    res = unmark_non_people_sensitive(conn, dry_run=not apply)
    for s in res["samples"]:
        print(f"    예) {s['photo_id']}  {s['path'] or '(경로 없음)'}  {s['caption'] or ''}".rstrip())
    if res["count"] > len(res["samples"]):
        print(f"    ... 그 밖에 {res['count'] - len(res['samples']):,}장")
    if not res["count"]:
        print("[i] 민감 표시를 풀 사진이 없습니다 (AI 분석이 끝난 사진 중 사람이 안 찍힌 사진이 없습니다).")
    elif not apply:
        print(f"[i] 민감 표시를 풀 수 있는 사진이 {res['count']:,}장입니다 (미리보기 — DB 는 그대로). "
              "대시보드 🛠 사진 관리 → 🛡️ 민감 사진 검토에서 고른 사진만 승인하거나, --apply 로 모두 실행하세요.")
    else:
        print(f"[+] 사람이 안 찍힌 사진 {res['count']:,}장 중 {res['unmarked']:,}장의 민감 표시를 풀었습니다 (관리자 승인 기록).")


def cmd_restore_auto_unmarked(conn, apply):
    res = restore_auto_unmarked(conn, None, dry_run=not apply)
    for s in res["samples"]:
        print(f"    예) {s['photo_id']}  {s['path'] or '(경로 없음)'}  {s['caption'] or ''}".rstrip())
    if res["count"] > len(res["samples"]):
        print(f"    ... 그 밖에 {res['count'] - len(res['samples']):,}장")
    if not res["count"]:
        print("[i] 예전에 자동으로 풀려 지금 풀려 있는 민감 사진이 없습니다.")
    elif not apply:
        print(f"[i] 다시 잠글 사진이 {res['count']:,}장입니다 (미리보기 — DB 는 그대로). --apply 로 실행하세요.")
    else:
        print(f"[+] 자동으로 풀렸던 민감 사진 {res['restored']:,}장을 다시 잠갔습니다.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models")
    p_a = sub.add_parser("analyze", help="아직 분석하지 않은 사진을 분석")
    p_a.add_argument("--limit", type=int, default=0)
    p_a.add_argument("--model", help="config.json 의 photo_ai.model 대신 이 모델")
    p_a.add_argument("--type", choices=["image", "video"], help="사진만 또는 동영상(대표 장면)만")
    p_a.add_argument("--retry-errors", action="store_true", help="실패한 지 하루가 안 된 사진도 바로 다시")
    p_a.add_argument("--redo", action="store_true", help="이미 분석한 사진도 모두 다시")
    p_a.add_argument("--rehint", action="store_true", help="참고 정보 없이 분석했지만 지금은 참고 정보가 있는 사진만 다시")
    p_a.add_argument("-v", "--verbose", action="store_true", help="사진마다 결과 출력")
    p_a.add_argument("--concurrency", type=int, default=None,
                     help=f"동시에 준비·요청할 사진 수 (기본: 로컬 LLM {DEFAULT_CONCURRENCY}, Gemini {GEMINI_CONCURRENCY}, 1 이면 한 장씩)")
    p_one = sub.add_parser("one", help="사진 하나 분석 (시험용)")
    p_one.add_argument("photo_id", type=int)
    p_one.add_argument("--model")
    sub.add_parser("stats")
    sub.add_parser("retag", help="저장된 응답에서 키워드를 지금 규칙으로 다시 정리 (모델 호출 없음)")
    p_t = sub.add_parser("tags")
    p_t.add_argument("--limit", type=int, default=50)
    p_u = sub.add_parser("unmark-non-people", help="AI 분석에서 사람이 안 찍혔다고 나온 민감 사진의 민감 표시를 풉니다 (기본은 미리보기)")
    p_u.add_argument("--apply", action="store_true", help="미리보기가 아니라 실제로 민감 표시를 풉니다 (관리자 승인)")
    p_u.add_argument("--dry-run", action="store_true", help="(기본값) 풀 사진만 확인하고 DB 는 그대로 둡니다")
    p_r = sub.add_parser("restore-auto-unmarked", help="예전에 자동으로 풀린 민감 사진(auto_unmark_sensitive)을 다시 잠급니다 (기본은 미리보기)")
    p_r.add_argument("--apply", action="store_true", help="미리보기가 아니라 실제로 다시 잠급니다")
    p_r.add_argument("--dry-run", action="store_true", help="(기본값) 대상만 확인하고 DB 는 그대로 둡니다")
    args = parser.parse_args()

    cfg = load_ai_config()
    pcfg = pix.load_config()
    if args.cmd == "models":
        try:
            cmd_models(cfg)
        except LLMError as exc:
            print(f"[!] {exc}")
            return 1
        return 0
    lock = None
    if args.cmd == "analyze":
        lock = acquire_ai_lock()
        if lock is None:
            print(f"[i] 사진 분석이 이미 실행 중이라 건너뜁니다 ({AI_LOCK})")
            return 0
        AI_CURRENT.unlink(missing_ok=True)   # 지난번에 마지막으로 분석한 사진이 남아 있지 않게
        print(f"[*] {datetime.now().isoformat(timespec='seconds')} analyze 시작", flush=True)
    conn = pix.connect(pcfg["db_path"])
    conn.execute("PRAGMA busy_timeout = 60000")
    try:
        if args.cmd == "analyze":
            cmd_analyze(conn, cfg, pcfg, args)
        elif args.cmd == "one":
            return cmd_one(conn, cfg, pcfg, args.photo_id, args.model)
        elif args.cmd == "stats":
            cmd_stats(conn)
        elif args.cmd == "retag":
            cmd_retag(conn, cfg)
        elif args.cmd == "tags":
            cmd_tags(conn, args.limit)
        elif args.cmd == "unmark-non-people":
            cmd_unmark_non_people(conn, apply=args.apply and not args.dry_run)
        elif args.cmd == "restore-auto-unmarked":
            cmd_restore_auto_unmarked(conn, apply=args.apply and not args.dry_run)
    except LLMError as exc:
        print(f"[!] {exc}")
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
