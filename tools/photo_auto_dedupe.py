#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""♻️ 자동 중복 정리 — 그림이 같은 사본을 규칙에 따라 자동으로 정리합니다.

세진 님 지시(2026-12-28): "어떤 이미지를 쓸 것인지는 heic나 용량으로 결정하고,
어디에 있는 것을 남길지는 구체적인 디렉토리명으로 결정하고, 회전이나 설명이나 테그는 병합하는걸로 하자."

3원칙 (화면 추천 photo_diff.best_of·best_same 과 같은 기준):
  1) 어떤 이미지(image_pick): HEIC(리사이즈·손상 아닌 정상 원본) > 해상도 > 큰 용량.
     용량 차이가 2% 또는 1KB 안이면 같은 화질로 보고 위치로 고릅니다.
  2) 어디에 남길지(location_pick): 이름 붙인 폴더 > 날짜 폴더 > 일반/루트 > '자동 올리기'.
     같은 등급이면 먼저 등록된(기존) 폴더 → 더 구체적인 하위 경로 → 먼저 등록된 사진(결정론적).
  3) 병합(merge): 버리는 사본의 설명·제목·좋아요·조회/클릭수, 민감·숨김(OR), 보기 회전(그림 방향차 turn 으로 화면 방향 보존),
     태그(user·ai·face), 빈 촬영 시각·GPS 를 남길 사진으로 옮깁니다.
     화질 좋은 이미지(A)와 위치 좋은 폴더(B)가 다르면 A 이미지를 B 폴더로 옮겨 남깁니다
     (photo_index.relocate_file — B 의 옛 파일은 휴지통에 복원 가능하게 백업, photo_relocations 기록으로 묶음 되돌리기 때 함께 복원).

규칙 1 — HEIC·JPG 같은 사진: 같은 순간에 찍힌 HEIC 와 JPG 가 픽셀까지 같거나(turn 허용) 픽셀 비교로 맞으면
  JPG 만 휴지통으로 옮기고 HEIC 원본을 남깁니다. 픽셀 비교가 없을 때만 EXIF 회전 보정 dHash ≤ 1 · pHash ≤ 2 를 함께 봅니다.
규칙 2 — 크기를 줄인 사본: 그림이 같고 화소 수가 사본의 1/0.75 배 이상 크면 원본을 남깁니다.
  해상도가 비슷하거나 색·글자·모자이크 같은 편집 흔적이 있으면 자동 처리하지 않습니다.
  회전해서 같은 그림이면 3원칙 회전 병합으로 처리합니다.
  양쪽 촬영 시각이 모두 초까지(19자) 있고 차이가 ±1초 이하이면서 픽셀 차이가 거의 같은 수준(평균 ≤ 1.0 · 칸 ≤ 4.0) 안이면 허용합니다.
  (일반 축소 한계 3.0·10.0 안이라도 1초 앞 연속 컷이 둘 다 들어와(실측 2.29·9.0 / 2.39·10.0) 실제 다른 사진이 섞이므로 엄격히 조였습니다)
  지각 해시는 엄격 기준(pHash ≤ 2 · dHash ≤ 1)을 만족하거나 pHash 가 완전히 같고(0) dHash 차이가 3비트 이하이면 허용합니다.
규칙 3 — 크기가 같은 JPG 사본: 촬영 정보만 다르고 압축된 그림 데이터가 바이트까지 같은 JPG 끼리는
  3원칙(pick_keeper: 화질 같으면 위치)으로 한 장만 남깁니다. 비슷한 정도로 판단하지 않습니다.
규칙 4 — 같은 해상도 재압축 JPG 사본: 둘 다 JPEG 이고 회전 보정 해상도·촬영 시각이 같고,
  픽셀 비교(돌림 0° · 평균 ≤ 1.0 · 칸 ≤ 4.0)를 통과했는데 압축 데이터는 다른 사본을 3원칙으로 정리합니다.
  양쪽 촬영 시각이 초까지 있으면 그 값이 같아야 하고, 적어도 한쪽이 날짜만(10자 YYYY-MM-DD)이면 날짜가 같으면 허용합니다.
  사본에만 JPEG 끝(EOI) 뒤 데이터(모션 포토 등)가 붙어 있으면 보류(conflict)합니다.
규칙 5 — 회전만 다른 사본: 같은 형식·화소 수, 촬영 시각이 같고 90/180/270° 돌리면 픽셀까지 같은 그림이면
  보기 회전을 병합(merged_rotation)해 화면 방향을 맞추고 3원칙으로 정리합니다.
충돌·보류 (절대 자동으로 옮기지 않고 관리자 알림으로):
  자르기/강조 박스 편집 · 사본에만 JPEG 끝 뒤 데이터 · 촬영 시각이 다름 · 해상도가 비슷하거나 원본에 촬영 시각이 없음 ·
  가장 큰 사진이 여러 장 · 같은 얼굴에 다른 이름 · 음성 메모 · 연표 사진 · 회전 병합이 안 되는 방향 차이 · HEIC 가 여러 장 …
  그림 비교가 아직 안 끝난 짝은 다음 실행에서 이어서 합니다.

비교는 photo_heic_pairs.compare_images 를 그대로 쓰고 결과는 photo_pair_checks 에 남깁니다.
파일은 apply_plan() 이 photo_index.trash_files() 로 옮기며(되돌릴 수 있음), 기본 실행은 dry-run(plan) 입니다.
스캔 끝의 자동 실행은 config.json photo_index.auto_dedupe 가 참일 때만 돕니다.

DB 잠김(database is locked) 대비:
  연결에 busy_timeout 60초·WAL 을 보장하고, 이관·사진 이력·자동 처리 로그·missing 갱신 같은 쓰기는
  잠기면 짧은 지수 백오프로 다시 시도합니다. 파일은 APPLY_CHUNK_SIZE(20)개 묶음 단위로 옮기고 항목마다
  이관·기록을 한 트랜잭션으로 커밋하며, 다시 시도해도 잠김이 풀리지 않으면 그 묶음을 원래 위치로 되돌리고
  안전하게 멈춥니다 — '파일만 휴지통 · 이관 누락' 고아를 남기지 않습니다.

사용법:
  photo_auto_dedupe.py plan [--budget SEC] [--json] [--show N]     지금 바로 자동 처리될 건수 · 충돌 알림 건수 (파일 안 옮김)
  photo_auto_dedupe.py apply [--budget SEC] [--yes]                plan 결과대로 자동 정리 실행
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import photo_diff  # noqa: E402
import photo_heic_pairs as heic  # noqa: E402
import photo_index as pix  # noqa: E402
import disk_detach  # noqa: E402  💾 디스크 안전 분리 — drain 중에는 자동 중복 정리를 멈춤

AUTO_ACTION = "auto_dedupe_done"        # 자동 정리 실행 기록 (photo_auto_log)
CONFLICT_ACTION = "auto_dedupe_conflict"  # 자동으로 못 한 충돌·애매한 쌍 (관리자 알림용)
NOTICE_DAYS = 30                        # 이 기간에 남긴 충돌만 알립니다 (사본 두 장이 아직 다 살아 있을 때만)
PHASH_MAX = 2                           # 회전 변형을 포함한 pHash 거리 한계 (엄격)
DHASH_MAX = 1                           # EXIF 회전을 보정한 dHash 거리 한계 (엄격)
AUTO_DEDUPE_BUDGET = 600.0              # 스캔 끝 자동 비교(after_scan)에 쓸 기본 시간(초). config photo_index.auto_dedupe_budget 로 바꿀 수 있음
HEIC_MAX_DIFF, HEIC_MAX_LOCAL = heic.MAX_DIFF, heic.MAX_LOCAL_DIFF   # 1.0 · 4.0 (같은 크기 HEIC·JPG)
RESIZE_MAX_DIFF, RESIZE_MAX_LOCAL = 3.0, 10.0                         # 크기를 줄인 사본 (photo_diff 실측 기준 — 이보다 다르면 확인 필요)
RESIZE_RELAX_MAX_DIFF, RESIZE_RELAX_MAX_LOCAL = 4.0, 15.0            # 크기 다른 사본 중 지각 해시(dHash≤1·pHash≤2)가 엄격히 같은 짝만 허용하는 완화 기준 (다시 압축·축소 오차)
RESIZE_TIME_TOLERANCE_S = 1.0            # 크기를 줄인 사본 — 양쪽 촬영 시각이 초까지 있을 때 허용하는 최대 시각 차이(±1초)
RESIZE_TIME_MAX_DIFF, RESIZE_TIME_MAX_LOCAL = HEIC_MAX_DIFF, HEIC_MAX_LOCAL   # ±1초 허용은 픽셀이 거의 같은 수준(1.0 · 4.0)일 때만
RESIZE_RELAX_PHASH_MAX = 0               # 크기를 줄인 사본 지각 해시 완화 기준 — pHash 는 완전히 같을 때(0)만
RESIZE_RELAX_DHASH_MAX = 3               # 크기를 줄인 사본 지각 해시 완화 기준 — dHash 3비트 차이까지
# 썸네일 빠른 비교가 '확실히 다름' 으로 저장한 값(기준 + 여유: 평균 ≥ 5.0 또는 칸 ≥ 16.0)은
# 실제 픽셀 차이보다 작게 적혀 있을 수 있어(썸네일에서만 잰 값), 완화 기준은 그 경계 안쪽에서만 씁니다.
# 이 안쪽 값은 전체 해상도 비교 결과입니다.
_RESIZE_THUMB_REJECT_DIFF = RESIZE_MAX_DIFF + 2.0     # 5.0 (photo_heic_pairs.THUMB_DIFF_MARGIN)
_RESIZE_THUMB_REJECT_LOCAL = RESIZE_MAX_LOCAL + 6.0   # 16.0 (photo_heic_pairs.THUMB_LOCAL_MARGIN)
ORIGINAL_PIXEL_RATIO = 0.75             # 사본 화소 수가 원본의 75% 이하여야 '명확히 원본'
KIND_HEIC = "HEIC·JPG"
KIND_RESIZED = "크기 다른 사본"
KIND_SAME = "크기 같은 사본"
KIND_RECOMP = "재압축 JPG 사본"
KIND_ROTATED = "회전 사본"
KIND_MIXED = "여러 장"
HEIC_RULE = "heic"
ORIGINAL_RULE = "original"
SAME_RULE = "same"
RECOMP_RULE = "recomp"
ROTATED_RULE = "rotated"
RULE_LABELS = {HEIC_RULE: "HEIC 원본 유지", ORIGINAL_RULE: "원본 유지", SAME_RULE: "같은 그림 한 장만 유지",
               RECOMP_RULE: "재압축 JPG 사본 정리", ROTATED_RULE: "회전 사본 정리"}
SAME_DETAIL = "그림 데이터가 바이트까지 같음"
RECOMP_DETAIL = "같은 해상도·같은 촬영 시각에 다시 압축한 사본"
ROTATED_DETAIL = "같은 해상도·같은 촬영 시각에 회전만 다른 사본"
RECOMP_MAX_DIFF, RECOMP_MAX_LOCAL = HEIC_MAX_DIFF, HEIC_MAX_LOCAL   # 1.0 · 4.0 (같은 크기 HEIC·JPG 와 같은 기준)
RECOMP_FORMATS = ("JPEG",)              # 규칙 4 는 JPEG ↔ JPEG 만 (MPO 등 제외)
AUTO_UPLOAD_FOLDER = "자동 올리기"        # 자동 업로드 사본이 모이는 폴더 — 정리 폴더 사본이 용량이 크거나 비슷하면 정리 폴더를 유지
AUTO_UPLOAD_KEEP_RATIO = 0.9             # '용량도 크거나 비슷함' 기준 (정리 폴더 사본 크기 ≥ 자동 올리기 사본 크기 × 0.9)
APPLY_CHUNK_SIZE = 20                   # 파일 이동·이관·기록을 묶는 단위 (잠김에 끊겨도 이 묶음 안에서만 되돌림)
LOCK_RETRY_DELAYS = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0)   # DB 잠김(locked/busy) 재시도 간격 — 짧은 지수 백오프(초)
AUTO_BUSY_TIMEOUT_MS = 60000            # DB 잠김 대비 busy_timeout (pix.connect 기본값과 같은 60초)
# HEIC·JPG 짝 화면에서 '중복이 아닌 다른 사진' 으로 보는 이유 (그림 자체가 다름) — 자동 정리 대상도 알림 대상도 아님
_NOT_DUPLICATE_PREFIXES = ("이미지가 다름", "가로세로 비율이 다름", "색이나 글자 등 그림이 다름")
_PENDING_PREFIXES = ("아직 그림을 비교하지 않음", "원본을 읽지 못해 그림을 비교하지 못함")
_PAIR_RE = re.compile(r"#(\d+)\s*↔\s*#(\d+)\s*\(([^)]*)\)")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ACTOR = "자동 중복 정리"


# ---------------------------------------------------------------- 공용 도우미

def _pixels(p):
    return (p.get("width") or 0) * (p.get("height") or 0)


def _shape(p):
    return tuple(sorted((p.get("width") or 0, p.get("height") or 0)))


def _full_time(p):
    return len(p.get("taken_at") or "") >= 19


def _date_only(p):
    """촬영 시각이 날짜만(10자 YYYY-MM-DD) 있는지."""
    t = p.get("taken_at") or ""
    return len(t) == 10 and _DATE_ONLY_RE.match(t) is not None


def _blocked(p):
    """민감·숨김 사진은 알리지 않고, 그림 데이터가 바이트까지 같은 사본(규칙 3)만 자동으로 정리합니다."""
    return bool(p.get("sensitive") or p.get("hidden"))


def _json_text(v):
    text = (v or "").strip()
    return "" if text in ("", "[]", "{}", "null") else text


def _chunks(items, size=400):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _ensure_connection(conn):
    """이 모듈이 쓰는 연결에 DB 잠김 대비 busy_timeout(60초)·WAL·synchronous=NORMAL 을 보장합니다."""
    try:
        pix.tune_connection(conn, busy_timeout_ms=AUTO_BUSY_TIMEOUT_MS)
    except Exception:   # noqa: BLE001 — PRAGMA 를 못 걸어도 아래 재시도로 버팀
        try:
            conn.execute(f"PRAGMA busy_timeout = {AUTO_BUSY_TIMEOUT_MS}")
        except Exception:   # noqa: BLE001
            pass


def _write(conn, fn):
    """한 트랜잭션으로 커밋하는 DB 쓰기 — 잠기면 짧은 지수 백오프(LOCK_RETRY_DELAYS)로 다시 시도합니다.
    fn 은 실패한 시도가 rollback 된 뒤 다시 실행해도 같은 결과가 되는(멱등) 작업이어야 합니다."""
    return pix.with_db_retry(conn, fn, immediate=True, commit=True, delays=tuple(LOCK_RETRY_DELAYS))


def _make_source(conn, cfg):
    """photo_id → 연결된 매체의 원본 경로 (없으면 None)."""
    roots = pix._connected_roots(cfg)

    def source(photo_id):
        return pix._find_source(conn, roots, photo_id)

    return source


def load_photos(conn, ids):
    """{id: {...}} — photo_diff.load() 결과에 dHash·orientation·수동 표시(photo_flags)를 더합니다."""
    photos = photo_diff.load(conn, ids)
    if not photos:
        return photos
    shas = {p["sha256"] for p in photos.values()}
    flags = {}
    for chunk in _chunks(shas):
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
                f"""SELECT sha256, sensitive, hidden, rotation, liked, disliked, view_count, click_count,
                           note, user_title, crop_json, highlights_json
                    FROM photo_flags WHERE sha256 IN ({marks})""", chunk):
            flags[r["sha256"]] = dict(r)
    seen = {}
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT id, dhash, orientation, camera_model, software FROM photos WHERE id IN ({marks})", chunk):
            p = photos.get(r["id"])
            if p is None:
                continue
            p.update(dict(r))
            f = flags.get(p["sha256"]) or {}
            for key in ("sensitive", "hidden", "rotation", "liked", "disliked", "view_count", "click_count",
                        "note", "user_title", "crop_json", "highlights_json"):
                p[key] = f.get(key) or (0 if key in ("sensitive", "hidden", "rotation", "liked", "disliked",
                                                     "view_count", "click_count") else None)
        for r in conn.execute(
                f"""SELECT photo_id, MIN(first_seen_at) AS first_seen_at FROM photo_files
                    WHERE missing = 0 AND photo_id IN ({marks}) GROUP BY photo_id""", chunk):
            seen[r["photo_id"]] = r["first_seen_at"]
    for pid, p in photos.items():
        p["first_seen_at"] = seen.get(pid)    # 규칙 4 남길 사진 동률 기준 (먼저 등록된 쪽)
    return photos


# ---------------------------------------------------------------- 그림 검증 (엄격)

def _corrected_dhash(p, source, cache):
    """EXIF 회전을 보정한 dHash (64비트 int). 바로 선 사진은 색인 때 저장한 dhash 를 그대로 씁니다."""
    pid = p["id"]
    if pid in cache:
        return cache[pid]
    value = None
    if (p.get("orientation") in (None, 1)) and p.get("dhash"):
        try:
            value = int(p["dhash"], 16)
        except ValueError:
            value = None
    if value is None:
        path = source(pid)
        if path is not None:
            try:
                from PIL import Image, ImageOps
                import numpy as np
                with pix.open_image_for_read(path) as img:
                    img.draft("L", (128, 128))
                    gray = ImageOps.exif_transpose(img).convert("L")
                    a = np.asarray(gray.resize((9, 8), Image.LANCZOS), dtype=np.int16)
                    value = int(pix._hash_bits_to_hex((a[:, 1:] > a[:, :-1]).flatten()), 16)
            except Exception:   # noqa: BLE001 — 해시를 못 구하면 저장된 값으로 대신합니다
                value = None
    if value is None and p.get("dhash"):
        try:
            value = int(p["dhash"], 16)
        except ValueError:
            value = None
    cache[pid] = value
    return value


def hashes_strict(a, b, source, cache):
    """(pHash 회전변형 거리 ≤ 2, dHash 보정 거리 ≤ 1). 구할 수 없으면 False."""
    try:
        if heic._distance(a, b) > PHASH_MAX:
            return False
    except (TypeError, ValueError):
        return False
    da = _corrected_dhash(a, source, cache)
    db = _corrected_dhash(b, source, cache)
    if da is None or db is None:
        return False
    return (da ^ db).bit_count() <= DHASH_MAX


def hashes_resize_ok(a, b, source, cache, strict=None):
    """규칙 2(크기 다른 사본) 지각 해시 허용 기준 — 엄격 기준(pHash ≤ 2 · dHash ≤ 1)을 만족하거나,
    pHash 가 완전히 같고(0) dHash 차이가 3비트 이하이면 허용합니다.
    (픽셀 차이가 일반 축소 한계 3.0·10.0 안이라는 확인은 부르는 쪽에서 합니다)"""
    if strict is None:
        strict = hashes_strict(a, b, source, cache)
    if strict:
        return True
    try:
        if heic._distance(a, b) != RESIZE_RELAX_PHASH_MAX:
            return False
    except (TypeError, ValueError):
        return False
    da = _corrected_dhash(a, source, cache)
    db = _corrected_dhash(b, source, cache)
    if da is None or db is None:
        return False
    return (da ^ db).bit_count() <= RESIZE_RELAX_DHASH_MAX


def _hash_gate_blocks(rule, pixel_same, a, b, source, cache):
    """지각 해시(dHash·pHash) 기준 때문에 자동 정리를 막아야 하는지.
    규칙 1(HEIC·JPG)은 photo_pair_checks 의 실제 픽셀 비교가 오류 없이 통과(돌림 0° · 평균 ≤ 1.0 · 칸 ≤ 4.0)한
    짝이면, 저장 해시가 조금 어긋나거나(예: dHash 2~3비트 차이, EXIF orientation 미보정 해시) 해도 막지 않습니다.
    규칙 2(크기 다른 사본)는 엄격 기준 또는 pHash 0 · dHash ≤ 3 완화 기준을 씁니다."""
    if rule == HEIC_RULE and pixel_same:
        return False
    if rule == ORIGINAL_RULE:
        return not hashes_resize_ok(a, b, source, cache)
    return not hashes_strict(a, b, source, cache)


def _resize_time_allowed(keep, drop, row):
    """규칙 2(크기 다른 사본)의 촬영 시각 ±1초 허용 — 양쪽 촬영 시각이 모두 초까지(19자) 있고
    절대 차이가 1초 이하이며, 픽셀이 거의 같음 수준(RESIZE_TIME_*: 평균 ≤ 1.0 · 칸 ≤ 4.0) 안일 때만 허용합니다.
    일반 축소 한계(3.0·10.0) 안이라도 1초 앞 연속 컷(DSC04781↔DSC04780 2.39·10.0, DSC04793↔DSC04791 2.29·9.0)이
    들어오는 것을 막기 위해 엄격하게 조인 기준입니다."""
    if not (_full_time(keep) and _full_time(drop)):
        return False
    kt, dt = keep.get("time"), drop.get("time")
    if kt is None or dt is None:
        return False
    if abs((kt - dt).total_seconds()) > RESIZE_TIME_TOLERANCE_S:
        return False
    if row is None or row["diff"] is None or row["local_diff"] is None:
        return False
    return row["diff"] <= RESIZE_TIME_MAX_DIFF and row["local_diff"] <= RESIZE_TIME_MAX_LOCAL


def _resize_relax_allowed(row, strict_hash):
    """크기가 다른 사본을 완화 기준(RESIZE_RELAX_*)까지 '같음' 으로 봐도 되는지.
    지각 해시(dHash·pHash)가 엄격히 같고, 저장된 픽셀 비교 값이 전체 해상도 비교 결과여야 합니다.
    썸네일 빠른 비교가 '확실히 다름' 으로 저장한 값(평균 ≥ 5.0 또는 칸 ≥ 16.0)은 썸네일에서만 잰
    근사치라 실제 차이를 작게 적어 둘 수 있으므로(예: 저장 3.59·23 → 실제 10.21·52) 완화하지 않습니다."""
    if not strict_hash or row is None or row["diff"] is None:
        return False
    return row["diff"] < _RESIZE_THUMB_REJECT_DIFF and (row["local_diff"] or 0) < _RESIZE_THUMB_REJECT_LOCAL


def _jpeg_picture_digest_data(data):
    """JPEG 바이트에서 촬영 정보(EXIF·XMP·주석 등)를 뺀 나머지의 SHA-256. 구조가 이상하면 None."""
    if data[:2] != b"\xff\xd8":
        return None
    digest, i = hashlib.sha256(), 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:        # 채움 바이트
            i += 1
            continue
        if marker == 0xDA:        # 여기부터 끝까지가 그림 데이터 (뒤에 붙은 데이터 포함)
            digest.update(data[i:])
            return digest.hexdigest()
        size = int.from_bytes(data[i + 2:i + 4], "big")
        if size < 2 or marker in (0x00, 0x01) or 0xD0 <= marker <= 0xD9:
            return None
        info_only = marker == 0xFE or (0xE0 <= marker <= 0xEF and marker not in (0xE2, 0xEE))
        if not info_only:
            digest.update(data[i:i + 2 + size])
        i += 2 + size
    return None


def jpeg_picture_digest(path):
    """JPEG 에서 촬영 정보(EXIF·XMP·주석 등)를 뺀 나머지의 SHA-256. JPEG 가 아니거나 구조가 이상하면 None.
    색에 영향을 주는 ICC·MPF(APP2)·Adobe(APP14) 와 그림 뒤에 붙은 데이터(모션 포토 동영상 등)는 비교에 넣습니다."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    return _jpeg_picture_digest_data(data)


def _tail_length(data):
    """JPEG 바이트에서 끝(EOI, FFD9) 뒤에 붙은 데이터의 길이. JPEG 가 아니거나 EOI 가 없으면 None."""
    if data[:2] != b"\xff\xd8":
        return None
    i = data.rfind(b"\xff\xd9")
    if i < 0:
        return None
    return len(data) - (i + 2)


def jpeg_info(path):
    """(jpeg_picture_digest, jpeg_tail_length) — 파일을 한 번만 읽습니다. JPEG 가 아니면 (None, None)."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None, None
    return _jpeg_picture_digest_data(data), _tail_length(data)


def _same_conflicts(keep, drop):
    """규칙 3·4 에서만 더 보는 충돌 — 3원칙(회전·촬영 시각·GPS 병합)으로 모두 풀려 지금은 추가 충돌이 없습니다.
    (저장된 EXIF 방향이 다르면 그림 방향차(turn)로 남길 사진의 보기 회전을 병합하고,
     촬영 시각·GPS 가 사본에만 있는 것은 carry_over 가 남길 사진의 빈 칸으로 채웁니다.)"""
    return []


def pair_turn_for(conn, keep, drop):
    """(turn, keep_is_first) — photo_pair_checks 의 그림 방향차. 비교 결과가 없으면 방향 정보가 같을 때만 0."""
    first, second = photo_diff.pair_order({"format": keep.get("format"), "sha256": keep["sha256"]},
                                          {"format": drop.get("format"), "sha256": drop["sha256"]})
    keep_is_first = first["sha256"] == keep["sha256"]
    row = conn.execute("SELECT turn, diff, error, version FROM photo_pair_checks WHERE heic_sha256 = ? AND jpg_sha256 = ?",
                       (first["sha256"], second["sha256"])).fetchone()
    if row is not None and row["version"] == heic.CHECK_VERSION and not row["error"] and row["diff"] is not None:
        return int(row["turn"] or 0) % 360, keep_is_first
    if _shape(keep) == _shape(drop) and (keep.get("orientation") or 1) == (drop.get("orientation") or 1):
        return 0, keep_is_first
    return None, keep_is_first


def rotation_merge_plan(conn, keep, drop):
    """남길 사진의 보기 회전을 사본의 화면 방향에 맞게 병합한 결과 (새 회전 또는 None, 이유)."""
    turn, keep_is_first = pair_turn_for(conn, keep, drop)
    return photo_diff.merged_rotation(keep.get("rotation"), drop.get("rotation"), turn, keep_is_first)


def _check_row(checks, a, b):
    first, second = photo_diff.pair_order(a, b)
    return checks.get((first["sha256"], second["sha256"]))


def jpeg_tail_length(path):
    """JPEG 끝(EOI, FFD9) 뒤에 붙은 데이터의 길이 (모션 포토·제조사 정보 등). JPEG 가 아니면 None."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    return _tail_length(data)


def _oriented_shape(p):
    """EXIF 방향(90° 회전 5~8)을 보정한 화면 기준 (가로, 세로)."""
    w, h = p.get("width") or 0, p.get("height") or 0
    if (p.get("orientation") or 1) in (5, 6, 7, 8):
        return (h, w)
    return (w, h)


def _recomp_eligible(a, b):
    """규칙 4 대상 조건 — 둘 다 JPEG · 회전 보정 해상도가 같음 · 촬영 시각이 같음.
    둘 다 초까지 있는 촬영 시각(19자)이면 그 값이 같아야 하고, 적어도 한쪽이 날짜만(10자 YYYY-MM-DD)이면
    날짜([:10])가 같으면 허용합니다 (재압축 JPG 의 촬영 시각이 날짜만 남는 경우 — 2020-11-06 등).
    둘 다 19자인데 값이 다르거나 날짜가 다르면 허용하지 않습니다.
    (픽셀 비교 통과 · turn 0° · diff ≤ 1.0 · local_diff ≤ 4.0 은 부르는 쪽에서 pixel_verdict 로 확인)"""
    if a.get("format") not in RECOMP_FORMATS or b.get("format") not in RECOMP_FORMATS:
        return False
    shape = _oriented_shape(a)
    if not shape[0] or not shape[1] or shape != _oriented_shape(b):
        return False
    ta, tb = a.get("taken_at") or "", b.get("taken_at") or ""
    fa, fb = _full_time(a), _full_time(b)
    if fa and fb:
        return ta[:19] == tb[:19]
    if not ((fa or _date_only(a)) and (fb or _date_only(b))):
        return False
    return ta[:10] == tb[:10]


def _rotated_merge_ok(keeper, drop, row, *, same_size=True):
    """회전만 다른 사본 — 픽셀 차이 한계 안이고, 보기 회전까지 반영한 화면 방향을 병합할 수 있으면 True.
    keep(남길 이미지)의 보기 회전을 drop(버려지는 사본)의 화면 방향에 맞게 photo_diff.merged_rotation 이 정합니다."""
    if not row or row["diff"] is None or not row["turn"]:
        return False
    lim = (HEIC_MAX_DIFF, HEIC_MAX_LOCAL) if same_size else (RESIZE_MAX_DIFF, RESIZE_MAX_LOCAL)
    if row["diff"] > lim[0] or row["local_diff"] > lim[1]:
        return False
    if not (_full_time(keeper) and _full_time(drop)):
        return False
    if (keeper.get("taken_at") or "")[:19] != (drop.get("taken_at") or "")[:19]:
        return False
    first, _second = photo_diff.pair_order(keeper, drop)
    keep_is_first = first.get("sha256") == keeper.get("sha256")
    rot, _why = photo_diff.merged_rotation(keeper.get("rotation"), drop.get("rotation"),
                                           int(row["turn"]) % 360, keep_is_first)
    return rot is not None


def _rotated_eligible(a, b, row):
    """규칙 5 대상 — 같은 형식·같은 화소 수의 두 사진이 돌리면 같은 그림이고(한계 안) 화면 방향을 병합할 수 있는 짝."""
    if a.get("format") != b.get("format"):
        return False
    if _shape(a) != _shape(b) or _pixels(a) != _pixels(b):
        return False
    return _rotated_merge_ok(a, b, row, same_size=True)


def _is_auto_upload_folder(folder):
    return AUTO_UPLOAD_FOLDER in (folder or "").split("/")


def _pick_keeper(members, photos):
    """3원칙 대표 — 화질(HEIC·해상도·용량)로 이미지를 고르고, 화질이 같으면 위치로 고릅니다."""
    return photo_diff.pick_keeper([photos[m] for m in members])


def _free_target_rel(conn, media_id, folder, kfile_rel, loc_file_rel, loc_photo_id):
    """남길 폴더에 화질 좋은 이미지를 놓을 경로 → (target_rel, None) 또는 (None, 이유).
    같은 형식이면 남길 위치의 파일 이름 그대로, 확장자가 다르면(HEIC↔JPG) 이미지 쪽 이름을 씁니다."""
    k_base, l_base = os.path.basename(kfile_rel), os.path.basename(loc_file_rel)
    k_ext = os.path.splitext(k_base)[1]
    l_stem = os.path.splitext(l_base)[0]
    candidates = []
    if k_ext.lower() == os.path.splitext(l_base)[1].lower():
        candidates.append(loc_file_rel)                 # 같은 형식 — 남길 위치의 이름 그대로
    candidates.append(f"{folder}/{k_base}" if folder else k_base)
    candidates.append(f"{folder}/{l_stem}{k_ext}" if folder else f"{l_stem}{k_ext}")
    seen = set()
    for target in candidates:
        if not target or target in seen:
            continue
        seen.add(target)
        row = conn.execute("SELECT id, photo_id, missing FROM photo_files WHERE media_id = ? AND rel_path = ?",
                           (media_id, target)).fetchone()
        if row is None:
            return target, None
        if target == loc_file_rel and row["photo_id"] == loc_photo_id:
            return target, None    # 정리할 사본이 있던 자리 — 휴지통으로 옮기면 비워짐 (계획 시점엔 아직 살아 있음)
    return None, "남길 폴더에 같은 이름의 파일이 이미 있음"


def plan_relocation(conn, keeper_id, member_ids, photos):
    """3원칙: 화질로 고른 이미지(keeper)가 위치로 고른 폴더(location)에 없으면 그 폴더로 옮길 계획.
    반환: (reloc dict 또는 None, 충돌 이유 또는 None).
    reloc: keep_file_id · from_rel · to_rel · location_id(위치를 가진 사진) · location_file_rel · media_id · target_folder"""
    kp = photos.get(keeper_id)
    members = [photos[m] for m in member_ids if m in photos]
    if kp is None or len(members) < 2:
        return None, None
    loc_id = photo_diff.location_pick(members)
    if loc_id is None or loc_id == keeper_id:
        return None, None
    loc_file = photo_diff.best_file(photos[loc_id])
    if not loc_file or not loc_file.get("rel_path") or loc_file.get("media_id") is None:
        return None, "남길 위치의 파일 경로를 알 수 없음"
    target_folder = loc_file["rel_path"].rpartition("/")[0]
    kfiles = [f for f in (kp.get("files") or []) if f.get("rel_path")]
    if not kfiles:
        return None, "남길 사진의 파일 정보가 없음"
    if any(f["rel_path"].rpartition("/")[0] == target_folder for f in kfiles):
        return None, None        # 이미 위치로 고른 폴더에 있음
    same_media = [f for f in kfiles if f.get("media_id") == loc_file.get("media_id")]
    if not same_media:
        return None, "화질 좋은 이미지와 남길 폴더가 서로 다른 매체에 있음"
    kfile = min(same_media, key=lambda f: (f.get("id") or 0))
    target_rel, why = _free_target_rel(conn, loc_file["media_id"], target_folder, kfile["rel_path"],
                                        loc_file["rel_path"], loc_id)
    if target_rel is None:
        return None, why
    return {"keep_file_id": kfile["id"], "from_rel": kfile["rel_path"], "to_rel": target_rel,
            "location_id": loc_id, "location_file_rel": loc_file["rel_path"],
            "location_file_id": loc_file.get("id"), "media_id": loc_file["media_id"],
            "target_folder": target_folder}, None


def _needs_compare(row):
    if row is None or row["version"] != heic.CHECK_VERSION:
        return True
    if row["error"]:
        try:
            return datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"]) > heic.CHECK_RETRY
        except (TypeError, ValueError):
            return True
    return False


def pixel_verdict(row, max_diff, max_local):
    """photo_pair_checks 행 → (상태, 설명, 한계값 이름).
    상태: same(그림 같음) · different(다른 그림/편집본) · rotated(방향이 다름) · pending(비교 전/실패)."""
    if row is None:
        return "pending", "아직 그림을 비교하지 않음", (max_diff, max_local)
    if row["version"] != heic.CHECK_VERSION:
        return "pending", "비교 방법이 바뀌어 다시 비교 필요", (max_diff, max_local)
    if row["error"]:
        return "pending", f"원본을 읽지 못해 그림을 비교하지 못함 ({row['error'][:60]})", (max_diff, max_local)
    if row["diff"] is None:
        return "different", "가로세로 비율이 다름 (잘라 냈거나 다른 사진)", (max_diff, max_local)
    if row["diff"] > max_diff or row["local_diff"] > max_local:
        return "different", f"색이나 글자 등 그림이 다름 (평균 {row['diff']} · 칸 {row['local_diff']})", (max_diff, max_local)
    if row["turn"]:
        return "rotated", f"사진 방향이 다름 ({row['turn']}° 돌려야 맞음)", (max_diff, max_local)
    return "same", f"그림 같음 (평균 {row['diff']} · 칸 {row['local_diff']})", (max_diff, max_local)


# ---------------------------------------------------------------- 충돌 검사 · 이관

def _face_center(f):
    return f["bbox_x"] + f["bbox_w"] / 2.0, f["bbox_y"] + f["bbox_h"] / 2.0


def _same_face_pos(a, b):
    ax, ay = _face_center(a)
    bx, by = _face_center(b)
    return abs(ax - bx) <= 0.08 and abs(ay - by) <= 0.08


def manual_faces(conn, sha):
    return conn.execute(
        """SELECT id, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding, person_id, source, ignored
           FROM photo_faces WHERE sha256 = ? AND source = 'manual' AND person_id IS NOT NULL
             AND COALESCE(ignored, 0) = 0""", (sha,)).fetchall()


def _face_conflict(conn, keep_sha, drop_sha):
    """같은 위치(같은 얼굴)에 양쪽이 서로 다른 사람 이름을 직접 지정했는지."""
    keep_manual = manual_faces(conn, keep_sha)
    if not keep_manual:
        return False
    for df in manual_faces(conn, drop_sha):
        for kf in keep_manual:
            if _same_face_pos(kf, df) and kf["person_id"] != df["person_id"]:
                return True
    return False


def pair_conflicts(conn, keep, drop, skip_folder_names=()):
    """자동 정리를 막아야 하는 충돌 사유 목록 (비어 있으면 충돌 없음 — 이관할 수 있는 것만 남음).
    3원칙(2026-12-28)으로 설명·제목·좋아요·민감/숨김·보기 회전·폴더 차이는 충돌이 아니라 병합/위치 선택으로
    처리합니다. 자르기·강조 편집, 촬영 시각이 다름, 음성 메모, 연표 사진, 같은 얼굴에 다른 이름만 막습니다.
    skip_folder_names 는 옛 호출과 호환용으로만 받습니다 (폴더 차이는 이제 위치 선택·이동으로 풉니다)."""
    why = []
    kc, dc = _json_text(keep.get("crop_json")), _json_text(drop.get("crop_json"))
    if dc and dc != kc:
        why.append("자르기 편집이 서로 다름" if kc else "사본에만 자르기 편집이 있음")
    kh, dh = _json_text(keep.get("highlights_json")), _json_text(drop.get("highlights_json"))
    if dh and dh != kh:
        why.append("강조 박스 편집이 서로 다름" if kh else "사본에만 강조 박스 편집이 있음")
    rot, why_rot = rotation_merge_plan(conn, keep, drop)
    if rot is None:
        why.append(why_rot or "보기 회전을 병합할 수 없음")
    kt, dt = keep.get("time"), drop.get("time")
    if kt and dt and kt != dt:
        why.append("촬영 시각이 다름")
    if _table_exists(conn, "photo_voice_notes") and conn.execute(
            "SELECT 1 FROM photo_voice_notes WHERE sha256 = ? LIMIT 1", (drop["sha256"],)).fetchone():
        why.append("음성 메모가 있음")
    if _table_exists(conn, "history_events") and conn.execute(
            "SELECT 1 FROM history_events WHERE photo_sha256 = ? LIMIT 1", (drop["sha256"],)).fetchone():
        why.append("연표 사진으로 쓰임")
    if _table_exists(conn, "photo_faces") and _face_conflict(conn, keep["sha256"], drop["sha256"]):
        why.append("같은 얼굴에 다른 이름이 지정됨")
    return why


def _carry_counts(conn, keep_sha, drop_sha):
    """조회수·클릭수 합산."""
    d = conn.execute("SELECT view_count, click_count FROM photo_flags WHERE sha256 = ?", (drop_sha,)).fetchone()
    if d is None:
        return []
    dv, dc = int(d["view_count"] or 0), int(d["click_count"] or 0)
    if not dv and not dc:
        return []
    k = conn.execute("SELECT view_count, click_count FROM photo_flags WHERE sha256 = ?", (keep_sha,)).fetchone()
    kv, kc = (int(k["view_count"] or 0), int(k["click_count"] or 0)) if k else (0, 0)
    conn.execute("INSERT OR IGNORE INTO photo_flags (sha256) VALUES (?)", (keep_sha,))
    conn.execute("UPDATE photo_flags SET view_count = ?, click_count = ?, updated_at = ? WHERE sha256 = ?",
                 (kv + dv, kc + dc, pix.now_iso(), keep_sha))
    return [label for label, n in (("조회수", dv), ("클릭수", dc)) if n]


def _carry_faces(conn, keep_sha, drop_sha, now=None):
    """남기는 사진에 없는 수동 얼굴 이름을 옮깁니다 (같은 위치의 얼굴이 있으면 그 얼굴에 이름을 붙임)."""
    if not _table_exists(conn, "photo_faces"):
        return 0
    now = now or pix.now_iso()
    keep_faces = conn.execute(
        "SELECT id, bbox_x, bbox_y, bbox_w, bbox_h, person_id, source, ignored FROM photo_faces WHERE sha256 = ?",
        (keep_sha,)).fetchall()
    copied = 0
    for df in manual_faces(conn, drop_sha):
        near = None
        if keep_faces:
            cand = min(keep_faces, key=lambda f: sum(abs(x - y) for x, y in zip(_face_center(f), _face_center(df))))
            if _same_face_pos(cand, df):
                near = cand
        if near is not None:
            if near["source"] == "manual" and near["person_id"] == df["person_id"] and not near["ignored"]:
                continue
            conn.execute(
                """UPDATE photo_faces SET person_id = ?, cluster_id = NULL, cluster_excluded = 0,
                       source = 'manual', ignored = 0, updated_at = ? WHERE id = ?""",
                (df["person_id"], now, near["id"]))
        else:
            conn.execute(
                """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding, person_id,
                       cluster_id, source, ignored, cluster_excluded, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 'manual', 0, 0, ?, ?)""",
                (keep_sha, df["bbox_x"], df["bbox_y"], df["bbox_w"], df["bbox_h"], df["score"], df["embedding"],
                 df["person_id"], now, now))
        copied += 1
    return copied


def carry_over(conn, keep_id, keep_sha, drop_id, drop_sha, actor=_ACTOR):
    """비충돌 메타데이터를 남길 사진으로 옮기고 옮긴 항목 이름들을 돌려줍니다."""
    copied = list(heic.carry_over(conn, {"id": keep_id, "sha256": keep_sha}, {"id": drop_id, "sha256": drop_sha},
                                  actor=actor) or [])
    copied += _carry_counts(conn, keep_sha, drop_sha)
    n_faces = _carry_faces(conn, keep_sha, drop_sha)
    if n_faces:
        copied.append(f"얼굴 이름 {n_faces}개")
    if copied:
        pix.record_photo_history(conn, keep_id, "tag_updated", actor=actor, sha256=keep_sha,
                                 detail=f"정리한 중복 사본 #{drop_id} 에서 가져옴: {', '.join(copied)}")
    return copied


# ---------------------------------------------------------------- 후보 · 계획 (dry-run)

def _split_heic_reasons(reasons):
    """HEIC·JPG 짝의 '확인 필요' 이유 → (중복이 아닌 이유, 기다릴 이유, 충돌 이유)."""
    not_dup, pending, conflict = [], [], []
    for r in reasons or []:
        if r.startswith(_NOT_DUPLICATE_PREFIXES):
            not_dup.append(r)
        elif r.startswith(_PENDING_PREFIXES):
            pending.append(r)
        else:
            conflict.append(r)
    return not_dup, pending, conflict


def _union_groups(edges):
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in edges:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
    groups = {}
    for x in list(parent):
        groups.setdefault(find(x), []).append(x)
    return [sorted(v) for v in groups.values() if len(v) >= 2]


def _rel_path(conn, photo_id):
    row = conn.execute("SELECT rel_path FROM photo_files WHERE photo_id = ? AND missing = 0 ORDER BY id LIMIT 1",
                       (photo_id,)).fetchone()
    return row[0] if row else None


def _path_of(photos, pid):
    p = photos.get(pid) or {}
    folders = sorted(p.get("folders") or ())
    return folders[0] if folders else ""


def build_plan(conn, cfg, *, source_path=None, budget=60.0):
    """자동 정리 계획. 파일은 옮기지 않고, 부족한 그림 비교(photo_pair_checks)만 채웁니다.
    반환: {"auto": [...], "conflict": [...], "pending": n, "skipped": n, "compared": n, "secs": ...}"""
    if disk_detach.active():   # 💾 디스크 분리 준비 중 — 새 계획을 세우지 않습니다
        return {"auto": [], "conflict": [], "pending": 0, "skipped": 0, "compared": 0, "secs": 0.0}
    started = time.monotonic()
    _ensure_connection(conn)
    if source_path is None:
        source_path = _make_source(conn, cfg)
    live = {r[0] for r in conn.execute("SELECT DISTINCT photo_id FROM photo_files WHERE missing = 0")}

    # 후보 1) HEIC·JPG 짝 (photo_heic_pairs 기준 — 같은 순간·같은 카메라)
    heic_pairs = []
    for g in heic.find_pairs(conn, "1"):
        h = g["heic"]
        if h["id"] not in live:
            continue
        for j in g["jpgs"]:
            if j["id"] in live:
                heic_pairs.append((h["id"], j["id"]))
    heic_pair_keys = {frozenset(p) for p in heic_pairs}

    # 후보 2) 크기가 다른 비슷한 쌍 (photo_similar_pairs — pHash 거리 엄격 기준)
    resized = []
    for r in conn.execute(
            """SELECT s.a, s.b FROM photo_similar_pairs s JOIN photos a ON a.id = s.a JOIN photos b ON b.id = s.b
                WHERE s.distance <= ? AND COALESCE(a.media_type, 'image') = 'image'
                  AND COALESCE(b.media_type, 'image') = 'image'
                  AND a.width IS NOT NULL AND a.height IS NOT NULL AND b.width IS NOT NULL AND b.height IS NOT NULL
                  AND (a.width != b.width OR a.height != b.height)""", (PHASH_MAX,)):
        key = frozenset((r["a"], r["b"]))
        if key in heic_pair_keys or r["a"] not in live or r["b"] not in live:
            continue
        resized.append((r["a"], r["b"]))

    # 후보 3) 크기가 같은 JPG 끼리 ('그림이 같은 사본' 보기와 같은 후보)
    same_size = [(a["id"], b["id"]) for a, b in photo_diff.same_candidates(conn, live)
                 if a["format"] in heic.JPG_FORMATS and b["format"] in heic.JPG_FORMATS]

    ids = {i for pairs in (heic_pairs, resized, same_size) for pair in pairs for i in pair}
    photos = load_photos(conn, ids)
    if not photos:
        return {"auto": [], "conflict": [], "pending": 0, "skipped": 0, "compared": 0,
                "secs": round(time.monotonic() - started, 1)}

    # 민감·숨김 사진은 규칙 1·2 와 알림에서 뺌 (규칙 3 은 지정이 같은 사진끼리만)
    visible = {pid for pid, p in photos.items() if not _blocked(p)}
    resized = [(a, b) for a, b in resized if a in visible and b in visible]

    # 1단계 — 아직 비교하지 않은 짝의 실제 그림을 budget 안에서 비교 (photo_pair_checks 에 저장)
    checks = photo_diff.load_checks(conn)
    todo = []
    for a_id, b_id in heic_pairs:
        a, b = photos.get(a_id), photos.get(b_id)
        if a is None or b is None or _blocked(a) or _blocked(b):
            continue
        if _needs_compare(_check_row(checks, a, b)):
            todo.append(photo_diff.pair_order(a, b))
    for a_id, b_id in resized:
        a, b = photos[a_id], photos[b_id]
        if _needs_compare(_check_row(checks, a, b)):
            todo.append(photo_diff.pair_order(a, b))
    for a_id, b_id in same_size:
        a, b = photos[a_id], photos[b_id]
        if _needs_compare(_check_row(checks, a, b)):
            todo.append(photo_diff.pair_order(a, b))
    compared = 0
    if todo:
        compared = heic.check_pairs(conn, todo, source_path, budget=budget)
        checks = photo_diff.load_checks(conn)

    # 2단계 — HEIC·JPG 짝을 최신 비교 결과로 다시 분류
    pairs_state = {}    # frozenset ids → dict(state, kind, reasons)
    edges = []
    rotated_edges = []  # 규칙 5 — 회전만 다른 사본 후보 (3-4단계에서 남길 쪽을 고름)
    conflict, conflict_keys = [], set()
    dhash_cache = {}

    def add_conflict(kind, ids, reasons, **extra):
        ids = list(ids)
        key = frozenset(ids) if len(ids) == 2 else frozenset(ids[:2])
        if len(ids) == 2 and key in conflict_keys:
            return
        if any(_blocked(photos[i]) for i in ids):
            extra["private"] = True      # 민감·숨김 사진: 알림·기록으로 남기지 않음 (record_conflicts)
        conflict.append({"kind": kind, "ids": ids, "reasons": list(reasons or []), **extra})
        if len(ids) == 2:
            conflict_keys.add(key)

    def note_pair(a_id, b_id, state, kind, reasons=None):
        pairs_state[frozenset((a_id, b_id))] = {"state": state, "kind": kind, "reasons": list(reasons or [])}

    fresh = heic.find_pairs(conn, "1")
    for g in fresh:
        h = g["heic"]
        if h["id"] not in live or h["id"] not in photos:
            continue
        for j in g["jpgs"]:
            a_id, b_id = h["id"], j["id"]
            if b_id not in live or b_id not in photos:
                continue
            if _blocked(photos[a_id]) or _blocked(photos[b_id]):
                continue
            not_dup, pending, conf = _split_heic_reasons(j["reasons"])
            if not_dup:
                note_pair(a_id, b_id, "skip", KIND_HEIC, not_dup)
                continue
            if pending or j["unchecked"]:
                note_pair(a_id, b_id, "pending", KIND_HEIC, pending or ["아직 그림을 비교하지 않음"])
                continue
            a, b = photos[a_id], photos[b_id]
            if j["kind"] == "check":
                # 그림은 같은데 메타데이터·이름·폴더 등 확인이 필요한 이유가 있음
                note_pair(a_id, b_id, "conflict", KIND_HEIC, conf)
                add_conflict(KIND_HEIC, [a_id, b_id], conf or ["확인 필요"])
                continue
            # kind == same — 여기에선 지각 해시(pHash·dHash) 엄격 기준과 추가 충돌만 확인
            # 실제 픽셀 비교가 오류 없이 통과한 HEIC·JPG 짝은 저장 해시가 1비트 넘게 달라도(예: dHash=2~3,
            # EXIF orientation 미보정 값) 여기서 막지 않습니다 — 충돌 안전장치는 아래 pair_conflicts 가 그대로 봅니다.
            pixel_same = pixel_verdict(_check_row(checks, a, b), HEIC_MAX_DIFF, HEIC_MAX_LOCAL)[0] in ("same", "rotated")
            if _hash_gate_blocks(HEIC_RULE, pixel_same, a, b, source_path, dhash_cache):
                note_pair(a_id, b_id, "conflict", KIND_HEIC, ["지각 해시(dHash·pHash)가 엄격 기준을 넘지 못함"])
                continue
            extra = pair_conflicts(conn, a, b)
            if extra:
                note_pair(a_id, b_id, "conflict", KIND_HEIC, extra)
                add_conflict(KIND_HEIC, [a_id, b_id], extra)
                continue
            note_pair(a_id, b_id, "same", KIND_HEIC)
            edges.append((a_id, b_id))

    # 3단계 — 크기를 줄인 사본 후보 분류
    for a_id, b_id in resized:
        if frozenset((a_id, b_id)) in pairs_state:
            continue
        a, b = photos[a_id], photos[b_id]
        row = _check_row(checks, a, b)
        verdict, detail, _lim = pixel_verdict(row, RESIZE_MAX_DIFF, RESIZE_MAX_LOCAL)
        if verdict == "pending":
            note_pair(a_id, b_id, "pending", KIND_RESIZED, [detail])
            continue
        # 지각 해시(dHash·pHash)가 엄격히 같은 짝만 완화 기준까지 '같음' 으로 봅니다
        strict_hash = hashes_strict(a, b, source_path, dhash_cache)
        if verdict == "different" and _resize_relax_allowed(row, strict_hash):
            verdict, detail, _lim = pixel_verdict(row, RESIZE_RELAX_MAX_DIFF, RESIZE_RELAX_MAX_LOCAL)
        if verdict == "different":
            if strict_hash:
                # 지각 해시는 거의 같은데 픽셀이 다름 → 색조·글자 편집 또는 재압축 의심 → 확인 필요
                note_pair(a_id, b_id, "conflict", KIND_RESIZED,
                          [f"그림이 조금 다름 (색조·글자 편집 또는 재압축 의심) — {detail}"])
                add_conflict(KIND_RESIZED, [a_id, b_id],
                             [f"그림이 조금 다름 (색조·글자 편집 또는 재압축 의심) — {detail}"])
            else:
                note_pair(a_id, b_id, "skip", KIND_RESIZED, [detail])
            continue
        if verdict == "rotated":
            # 회전만 다른 사본 — 3-4단계에서 남길 이미지를 고른 뒤 화면 방향을 병합할 수 있는지 확인합니다
            rotated_edges.append((a_id, b_id))
            continue
        if not hashes_resize_ok(a, b, source_path, dhash_cache, strict=strict_hash):
            note_pair(a_id, b_id, "skip", KIND_RESIZED, ["지각 해시가 엄격 기준과 다름"])
            continue
        pa, pb = _pixels(a), _pixels(b)
        big, small = (a, b) if pa >= pb else (b, a)
        if pa == pb:
            note_pair(a_id, b_id, "conflict", KIND_RESIZED, ["해상도가 비슷해 원본을 정하지 못함"])
            add_conflict(KIND_RESIZED, [a_id, b_id], ["해상도가 비슷해 원본을 정하지 못함"])
            continue
        if not _full_time(big):
            note_pair(a_id, b_id, "conflict", KIND_RESIZED, ["원본 후보에 촬영 시각이 없음"])
            add_conflict(KIND_RESIZED, [a_id, b_id], ["원본 후보에 촬영 시각이 없음"])
            continue
        note_pair(a_id, b_id, "same", KIND_RESIZED)
        edges.append((a_id, b_id))

    # 3-2단계 — 크기가 같은 JPG: 그림 데이터가 바이트까지 같은 사본(규칙 3) · 같은 해상도 재압축 사본(규칙 4)
    infos, same_edges, recomp_edges = {}, [], []      # pid → (그림 데이터 digest, JPEG 끝 뒤 데이터 길이)

    def info_of(pid):
        if pid not in infos:
            path = source_path(pid)
            infos[pid] = jpeg_info(path) if path is not None else (None, None)
        return infos[pid]

    def digest_of(pid):
        return info_of(pid)[0]

    for a_id, b_id in same_size:
        a, b = photos[a_id], photos[b_id]
        verdict, detail, _lim = pixel_verdict(_check_row(checks, a, b), HEIC_MAX_DIFF, HEIC_MAX_LOCAL)
        if verdict == "pending":
            note_pair(a_id, b_id, "pending", KIND_SAME, [detail])
            continue
        if verdict == "rotated":
            # 회전만 다른 사본 — 3-4단계(규칙 5)에서 남길 이미지를 고르고 화면 방향을 병합할 수 있는지 확인합니다
            rotated_edges.append((a_id, b_id))
            continue
        if verdict == "same":
            da, db = digest_of(a_id), digest_of(b_id)
            if da is not None and db is not None:
                if da == db:
                    # 규칙 3 — 크기가 같고 그림 데이터가 바이트까지 같은 JPG 사본
                    # (민감·숨김 지정이 다르면 3원칙의 병합으로 남길 사진에 하나라도 지정된 쪽을 남깁니다)
                    note_pair(a_id, b_id, "same", KIND_SAME)
                    same_edges.append((a_id, b_id))
                    continue
                if _recomp_eligible(a, b):
                    # 규칙 4 — 같은 해상도·같은 촬영 시각에 다시 압축한 JPG 사본 (3-3단계에서 남길 쪽을 고름)
                    recomp_edges.append((a_id, b_id))
                    continue
        # 그림이 다르거나 · 촬영 시각·해상도가 달라 자동 정리 대상이 아님
        note_pair(a_id, b_id, "skip", KIND_SAME, [detail])
    edges += same_edges
    same_sets = [set(g) for g in _union_groups(same_edges)]

    # 4단계 — 그림이 같은 것끼리 묶고, 묶음마다 3원칙으로 이미지(화질)와 남길 사진을 고름
    auto = []
    groups = _union_groups(edges)
    keeper_pairs = []   # (keep_id, drop_id, rule)
    group_members = {}  # keeper_id → 묶음 전체 id (위치 이동 계획에 씀)
    for members in groups:
        heifs = [m for m in members if (photos[m].get("format") == "HEIF")]
        twins = set()       # 남길 사진과 그림 데이터가 바이트까지 같은 사본 (규칙 3)
        if heifs:
            if len(heifs) > 1:
                add_conflict(KIND_MIXED, members, ["HEIC(원본 형식)가 여러 장이라 원본을 고르지 못함"])
                continue
            keeper = heifs[0]
            rule = HEIC_RULE
            if any(_pixels(photos[m]) > _pixels(photos[keeper]) for m in members if m != keeper):
                add_conflict(KIND_HEIC, members, ["HEIC 보다 해상도가 큰 사진이 있어 자동 정리 보류"])
                continue
        else:
            ordered = sorted(members, key=lambda m: (-_pixels(photos[m]), m))
            top_px = _pixels(photos[ordered[0]])
            tops = {m for m in members if _pixels(photos[m]) == top_px}
            if len(tops) > 1:
                if not any(tops <= s for s in same_sets):
                    add_conflict(KIND_RESIZED, members, ["가장 큰 사진이 여러 장이라 원본을 고르지 못함"])
                    continue
                # 바이트까지 같은 사본끼리면 3원칙(용량·위치)으로 남길 사진을 고릅니다
                keeper = _pick_keeper(sorted(tops), photos)
                twins = tops - {keeper}
            else:
                keeper = ordered[0]
            rest = [m for m in ordered if m != keeper and m not in twins]
            if top_px <= 0:
                add_conflict(KIND_RESIZED, members, ["가장 큰 사진이 여러 장이라 원본을 고르지 못함"])
                continue
            if any(_pixels(photos[m]) / top_px > ORIGINAL_PIXEL_RATIO for m in rest):
                add_conflict(KIND_RESIZED, members, [
                    f"해상도가 비슷해 원본을 정하지 못함 (원본 {_pixels(photos[keeper]):,} 화소 · 사본 "
                    f"{_pixels(photos[rest[0]]):,} 화소)"])
                continue
            if rest and not _full_time(photos[keeper]):
                add_conflict(KIND_RESIZED, members, ["원본 후보에 촬영 시각이 없음"])
                continue
            rule = ORIGINAL_RULE
        group_members[keeper] = members
        for drop in members:
            if drop != keeper:
                keeper_pairs.append((keeper, drop, SAME_RULE if drop in twins else rule))

    # 남길 사진 ↔ 사본 사이 그림 비교가 아직 없으면 그 짝만 이어서 비교
    missing = [(k, d) for k, d, _r in keeper_pairs if k in photos and d in photos
               and _needs_compare(_check_row(checks, photos[k], photos[d]))]
    if missing:
        left = max(0.0, budget - (time.monotonic() - started))
        if left > 0:
            compared += heic.check_pairs(conn, [photo_diff.pair_order(photos[k], photos[d]) for k, d in missing],
                                         source_path, budget=left)
            checks = photo_diff.load_checks(conn)

    reloc_cache = {}
    for keeper, drop, rule in keeper_pairs:
        kp, dp = photos[keeper], photos[drop]
        row = _check_row(checks, kp, dp)
        same_shape = _shape(kp) == _shape(dp)
        lim = (HEIC_MAX_DIFF, HEIC_MAX_LOCAL) if same_shape else (RESIZE_MAX_DIFF, RESIZE_MAX_LOCAL)
        verdict, detail, _ = pixel_verdict(row, *lim)
        if verdict == "different" and not same_shape and _resize_relax_allowed(
                row, hashes_strict(kp, dp, source_path, dhash_cache)):
            # 크기 다른 사본은 지각 해시가 엄격히 같은 짝에 한해 완화 기준까지 '같음' 으로 봅니다
            verdict, detail, _ = pixel_verdict(row, RESIZE_RELAX_MAX_DIFF, RESIZE_RELAX_MAX_LOCAL)
        kind = {HEIC_RULE: KIND_HEIC, SAME_RULE: KIND_SAME}.get(rule, KIND_RESIZED)
        if verdict == "pending":
            note_pair(keeper, drop, "pending", kind, [detail])
            continue
        if verdict == "rotated" and rule == HEIC_RULE:
            # HEIC·JPG 짝의 그림 방향은 회전 병합으로 맞춥니다 (pair_conflicts 가 호환 여부를 봅니다)
            detail = f"그림 같음 — {detail}"
        elif verdict != "same":
            state = "conflict" if verdict == "rotated" else "skip"
            note_pair(keeper, drop, state, kind, [detail])
            if state == "conflict":
                add_conflict(kind, [keeper, drop], [detail], keep_id=keeper, drop_id=drop)
            continue
        # 바이트까지 같은 그림은 해시를 다시 볼 필요가 없음 (저장된 해시는 색인 시점에 따라 조금 다를 수 있음)
        # HEIC·JPG(규칙 1)는 실제 픽셀 비교를 통과(HEIC 기준)했으면 지각 해시가 어긋나도 막지 않습니다
        heic_pixel_same = pixel_verdict(row, HEIC_MAX_DIFF, HEIC_MAX_LOCAL)[0] in ("same", "rotated")
        if rule != SAME_RULE and _hash_gate_blocks(rule, heic_pixel_same, kp, dp, source_path, dhash_cache):
            note_pair(keeper, drop, "conflict", kind, ["지각 해시(dHash·pHash)가 엄격 기준을 넘지 못함"])
            add_conflict(kind, [keeper, drop], ["지각 해시(dHash·pHash)가 엄격 기준을 넘지 못함"],
                         keep_id=keeper, drop_id=drop)
            continue
        why = pair_conflicts(conn, kp, dp)
        if rule == ORIGINAL_RULE and "촬영 시각이 다름" in why and _resize_time_allowed(kp, dp, row):
            # 크기를 줄인 사본은 양쪽 촬영 시각이 초까지 있고 ±1초 이하 + 픽셀 거의 같음(1.0·4.0)이면 같은 순간으로 봅니다
            why = [w for w in why if w != "촬영 시각이 다름"]
        if rule == SAME_RULE:
            why += _same_conflicts(kp, dp)
            detail = SAME_DETAIL
        if why:
            add_conflict(kind, [keeper, drop], why, keep_id=keeper, drop_id=drop)
            continue
        if keeper not in reloc_cache:
            reloc_cache[keeper] = plan_relocation(conn, keeper, group_members.get(keeper, [keeper, drop]), photos)
        reloc, reloc_why = reloc_cache[keeper]
        if reloc_why:
            add_conflict(kind, [keeper, drop], [f"이미지를 위치로 고른 폴더로 옮길 수 없음 — {reloc_why}"],
                         keep_id=keeper, drop_id=drop)
            continue
        keep_path = source_path(keeper)
        auto.append({
            "rule": rule, "kind": kind, "keep_id": keeper, "drop_id": drop,
            "private": _blocked(kp), "keep_sha": kp["sha256"], "drop_sha": dp["sha256"],
            "keep_path": str(keep_path) if keep_path is not None else None,
            "keep_rel": _rel_path(conn, keeper), "drop_rel": _rel_path(conn, drop),
            "keep_rel_final": reloc["to_rel"] if reloc else _rel_path(conn, keeper),
            "relocate": reloc,
            "detail": detail, "reason": f"{RULE_LABELS[rule]} · {detail}",
        })

    # 3-3단계 (규칙 4) — 같은 해상도·같은 촬영 시각에 다시 압축한 JPG 사본
    #   3원칙: 화질(용량 2% 이상 차이)로 이미지를 고르고, 화질이 비슷하면 위치(이름 붙인 폴더 > 날짜 폴더 > 자동 올리기)로
    #   고릅니다. 고른 이미지가 다른 폴더(위치)에 있으면 그 폴더로 이미지를 옮겨 남깁니다(plan_relocation).
    if recomp_edges:
        busy = {m for g in groups for m in g}      # 다른 규칙(HEIC·크기 다른 사본·규칙 3)으로 이미 묶인 사진

        def tail_of(pid):
            return info_of(pid)[1]                 # 3-2단계에서 이미 읽은 파일의 JPEG 끝 뒤 데이터 길이

        for members in _union_groups(recomp_edges):
            if any(m in busy for m in members):
                for i, x in enumerate(members):
                    for y in members[i + 1:]:
                        note_pair(x, y, "skip", KIND_RECOMP, ["다른 규칙으로 정리 중인 사진과 겹침"])
                continue
            keeper = _pick_keeper(members, photos)
            if keeper is None:
                for i, x in enumerate(members):
                    for y in members[i + 1:]:
                        note_pair(x, y, "conflict", KIND_RECOMP, ["폴더 정보가 없어 유지할 사진을 정하지 못함"])
                        add_conflict(KIND_RECOMP, [x, y], ["폴더 정보가 없어 유지할 사진을 정하지 못함"])
                continue
            kp = photos[keeper]
            drops = [m for m in members if m != keeper]
            blocked_drops = []
            for drop in drops:
                dp = photos[drop]
                detail = pixel_verdict(_check_row(checks, kp, dp), RECOMP_MAX_DIFF, RECOMP_MAX_LOCAL)[1]
                reasons = pair_conflicts(conn, kp, dp, skip_folder_names=(AUTO_UPLOAD_FOLDER,))
                reasons += _same_conflicts(kp, dp)
                drop_tail, keep_tail = tail_of(drop), tail_of(keeper)
                if drop_tail and drop_tail != keep_tail:
                    reasons.append("사본에만 JPEG 끝 뒤 데이터가 붙어 있음 (모션 포토 등)")
                if reasons:
                    note_pair(keeper, drop, "conflict", KIND_RECOMP, reasons)
                    add_conflict(KIND_RECOMP, [keeper, drop], reasons, keep_id=keeper, drop_id=drop)
                    blocked_drops.append(drop)
            if blocked_drops:
                # 한 사본이라도 충돌하면 이 묶음 전체를 자동 정리하지 않습니다
                for drop in drops:
                    if drop not in blocked_drops:
                        note_pair(keeper, drop, "conflict", KIND_RECOMP, ["같은 묶음의 다른 사본과 충돌이 있어 함께 보류"])
                continue
            reloc, reloc_why = plan_relocation(conn, keeper, members, photos)
            if reloc_why:
                for drop in drops:
                    note_pair(keeper, drop, "conflict", KIND_RECOMP, [reloc_why])
                    add_conflict(KIND_RECOMP, [keeper, drop], [f"이미지를 위치로 고른 폴더로 옮길 수 없음 — {reloc_why}"],
                                 keep_id=keeper, drop_id=drop)
                continue
            keep_path = source_path(keeper)
            for drop in drops:
                dp = photos[drop]
                detail = pixel_verdict(_check_row(checks, kp, dp), RECOMP_MAX_DIFF, RECOMP_MAX_LOCAL)[1]
                note_pair(keeper, drop, "same", KIND_RECOMP)
                auto.append({
                    "rule": RECOMP_RULE, "kind": KIND_RECOMP, "keep_id": keeper, "drop_id": drop,
                    "private": _blocked(kp), "keep_sha": kp["sha256"], "drop_sha": dp["sha256"],
                    "keep_path": str(keep_path) if keep_path is not None else None,
                    "keep_rel": _rel_path(conn, keeper), "drop_rel": _rel_path(conn, drop),
                    "keep_rel_final": reloc["to_rel"] if reloc else _rel_path(conn, keeper),
                    "relocate": reloc,
                    "detail": f"{RECOMP_DETAIL} — {detail}",
                    "reason": f"{RULE_LABELS[RECOMP_RULE]} · {RECOMP_DETAIL} — {detail}",
                })

    # 3-4단계 (규칙 5) — 회전만 다른 사본 (같은 화소 수 또는 크기를 줄인 사본, 촬영 시각이 같고 돌리면 같은 그림).
    #   남길 이미지는 3원칙(화질·위치)으로 고르고, 버려지는 사본의 화면 방향은 보기 회전 병합으로 맞춥니다.
    if rotated_edges:
        busy = {m for g in groups for m in g}     # 다른 규칙(HEIC·크기 다른 사본·규칙 3)으로 이미 묶인 사진
        if recomp_edges:
            busy |= {m for g in _union_groups(recomp_edges) for m in g}
        for members in _union_groups(rotated_edges):
            if any(m in busy for m in members):
                for i, x in enumerate(members):
                    for y in members[i + 1:]:
                        note_pair(x, y, "skip", KIND_ROTATED, ["다른 규칙으로 정리 중인 사진과 겹침"])
                continue
            keeper = _pick_keeper(members, photos)
            if keeper is None:
                for i, x in enumerate(members):
                    for y in members[i + 1:]:
                        note_pair(x, y, "conflict", KIND_ROTATED, ["폴더 정보가 없어 유지할 사진을 정하지 못함"])
                        add_conflict(KIND_ROTATED, [x, y], ["폴더 정보가 없어 유지할 사진을 정하지 못함"])
                continue
            kp = photos[keeper]
            drops = [m for m in members if m != keeper]
            blocked_drops = []
            for drop in drops:
                dp = photos[drop]
                row = _check_row(checks, kp, dp)
                reasons = pair_conflicts(conn, kp, dp, skip_folder_names=(AUTO_UPLOAD_FOLDER,))
                reasons += _same_conflicts(kp, dp)
                same_size = _shape(kp) == _shape(dp) and _pixels(kp) == _pixels(dp)
                if not _rotated_merge_ok(kp, dp, row, same_size=same_size):
                    reasons.append("회전해 맞는 같은 그림이 아님")
                if reasons:
                    note_pair(keeper, drop, "conflict", KIND_ROTATED, reasons)
                    add_conflict(KIND_ROTATED, [keeper, drop], reasons, keep_id=keeper, drop_id=drop)
                    blocked_drops.append(drop)
            if blocked_drops:
                for drop in drops:
                    if drop not in blocked_drops:
                        note_pair(keeper, drop, "conflict", KIND_ROTATED, ["같은 묶음의 다른 사본과 충돌이 있어 함께 보류"])
                continue
            reloc, reloc_why = plan_relocation(conn, keeper, members, photos)
            if reloc_why:
                for drop in drops:
                    note_pair(keeper, drop, "conflict", KIND_ROTATED, [reloc_why])
                    add_conflict(KIND_ROTATED, [keeper, drop], [f"이미지를 위치로 고른 폴더로 옮길 수 없음 — {reloc_why}"],
                                 keep_id=keeper, drop_id=drop)
                continue
            keep_path = source_path(keeper)
            for drop in drops:
                dp = photos[drop]
                row = _check_row(checks, kp, dp)
                note_pair(keeper, drop, "same", KIND_ROTATED)
                detail = f"{ROTATED_DETAIL} — {row['turn']}° 회전하면 같은 그림 (평균 {row['diff']} · 칸 {row['local_diff']})"
                auto.append({
                    "rule": ROTATED_RULE, "kind": KIND_ROTATED, "keep_id": keeper, "drop_id": drop,
                    "private": _blocked(kp), "keep_sha": kp["sha256"], "drop_sha": dp["sha256"],
                    "keep_path": str(keep_path) if keep_path is not None else None,
                    "keep_rel": _rel_path(conn, keeper), "drop_rel": _rel_path(conn, drop),
                    "keep_rel_final": reloc["to_rel"] if reloc else _rel_path(conn, keeper),
                    "relocate": reloc,
                    "detail": detail, "reason": f"{RULE_LABELS[ROTATED_RULE]} · {detail}",
                })

    # 분류 단계에서 남긴 충돌 중 아직 결과에 없는 것
    for key, st in pairs_state.items():
        if st["state"] == "conflict" and key not in conflict_keys and len(key) == 2:
            add_conflict(st["kind"], sorted(key), st["reasons"])

    pending = sum(1 for st in pairs_state.values() if st["state"] == "pending")
    skipped = sum(1 for st in pairs_state.values() if st["state"] == "skip")
    return {"auto": auto, "conflict": conflict, "pending": pending, "skipped": skipped, "compared": compared,
            "secs": round(time.monotonic() - started, 1)}


# ---------------------------------------------------------------- 실행 (apply)

def _restore_drops(conn, cfg, batch, drop_ids):
    """방금 휴지통으로 옮긴 사본(드롭)을 표준 restore_trash_files 로 원래 위치에 되돌립니다."""
    drop_ids = list(drop_ids or ())
    if not drop_ids:
        return 0
    ids = [r[0] for r in conn.execute(
        f"SELECT id FROM photo_trash WHERE batch = ? AND restored_at IS NULL AND purged_at IS NULL\n"
        f"  AND photo_id IN ({','.join('?' * len(drop_ids))})", (batch, *drop_ids))]
    if not ids:
        return 0
    try:
        return int(pix.restore_trash_files(conn, cfg, ids).get("restored", 0))
    except Exception as exc:   # noqa: BLE001 — 되돌리기마저 잠겨도 원래 오류를 가리지 않고 기록만 남김
        print(f"[!] 잠긴 항목 되돌림 실패: {type(exc).__name__}: {exc}", flush=True)
        return 0


def apply_plan(conn, cfg, plan, *, actor=_ACTOR):
    """계획의 auto 항목을 실행합니다 — 남길 사진 원본 SHA-256 확인 → 사본 파일을 휴지통(reason=duplicate)으로 →
    비충돌 정보 이관 → photo_history·photo_auto_log 기록.

    DB 잠김(database is locked) 대비:
      · 연결에 busy_timeout(60초)을 보장하고, 쓰기는 잠기면 짧은 지수 백오프로 다시 시도합니다(_write).
      · APPLY_CHUNK_SIZE 묶음 단위로 옮기고, 항목마다 이관·이력·로그를 한 트랜잭션으로 커밋합니다.
        (파일을 옮기기 전에 DB 쓰기 잠금을 잡을 수 있는지도 먼저 확인합니다.)
      · 이관·기록을 다시 시도해도 잠김이 풀리지 않으면 그 항목을 포함해 같은 묶음에서 옮긴 사본을
        모두 원래 위치로 되돌리고 안전하게 멈춥니다 — '파일만 휴지통 · 이관 누락' 고아를 남기지 않습니다.
    """
    _ensure_connection(conn)
    decisions = list(plan.get("auto") or [])
    out = {"moved": 0, "batch": None, "skipped": [], "carried": [], "done": [], "relocated": []}
    if not decisions:
        return out
    ready = []
    for d in decisions:
        kp = d.get("keep_path") or None
        ok = False
        try:
            ok = bool(kp) and pix.sha256_file(kp) == d["keep_sha"]
        except OSError:
            ok = False
        if not ok:
            out["skipped"].append({"keep_id": d["keep_id"], "drop_id": d["drop_id"],
                                   "reason": "남길 사진 원본을 확인할 수 없음"})
            continue
        reloc = d.get("relocate") or None
        if reloc:
            frow = conn.execute("SELECT id, photo_id, rel_path, size_bytes FROM photo_files WHERE id = ? AND missing = 0",
                                (reloc.get("keep_file_id"),)).fetchone()
            if frow is None or frow["photo_id"] != d["keep_id"] or frow["rel_path"] != reloc.get("from_rel"):
                out["skipped"].append({"keep_id": d["keep_id"], "drop_id": d["drop_id"],
                                       "reason": "이미지 위치 이동 계획이 지금 파일과 맞지 않음"})
                continue
        ready.append(d)
    if not ready:
        return out

    def finish_item(batch, d, extra_note=None):
        """항목 하나의 이관 + 사진 이력 + 자동 처리 로그 (부르는 쪽 트랜잭션 안에서, 다시 실행해도 같은 결과)."""
        keep_id, drop_id = d["keep_id"], d["drop_id"]
        copied = carry_over(conn, keep_id, d["keep_sha"], drop_id, d["drop_sha"], actor=actor)
        pix.record_photo_history(conn, drop_id, "duplicate_cleanup", actor=actor, sha256=d["drop_sha"],
                                 detail=f"중복 사본 정리 — #{keep_id} 유지 · {d['reason']} · 휴지통({batch})")
        detail = f"#{keep_id} 유지 · #{drop_id} 휴지통 ({d['reason']})"
        if copied:
            detail += f" — 옮김: {', '.join(copied)}"
        if extra_note:
            detail += f" — {extra_note}"
        pix.record_auto_log(conn, AUTO_ACTION,
                            target=(f"#{drop_id}" if d.get("private") else d.get("drop_rel") or f"#{drop_id}"),
                            detail=detail, photo_id=drop_id, sha256=d["drop_sha"])
        return copied

    batch = pix.new_batch("duplicate")
    out["batch"] = batch
    for start in range(0, len(ready), APPLY_CHUNK_SIZE):
        chunk = ready[start:start + APPLY_CHUNK_SIZE]
        # 파일을 옮기기 전에 DB 쓰기 잠금이 잡히는지 먼저 확인 — 잠겨 있으면 옮기지 않고 멈춥니다
        try:
            _write(conn, lambda: None)
        except sqlite3.Error as exc:
            out["skipped"].append({"reason": f"DB 잠김으로 남은 {len(ready) - start}건을 시작하지 못함 ({exc})"})
            print(f"[!] DB 잠김으로 자동 정리를 멈춥니다 — 남은 {len(ready) - start}건은 다음 실행에서 이어서", flush=True)
            break
        drop_ids = sorted({d["drop_id"] for d in chunk})
        file_ids = [r[0] for r in conn.execute(
            f"SELECT id FROM photo_files WHERE missing = 0 AND photo_id IN ({','.join('?' * len(drop_ids))})", drop_ids)]
        kept = {d["drop_id"]: (d["keep_id"], d.get("keep_rel_final") or d.get("keep_rel")) for d in chunk}
        try:
            # 파일 하나씩 옮기며 사진함 기록(photo_trash · photo_files.missing)을 남깁니다 — 잠기면 이어서 다시 시도
            res = _write(conn, lambda: pix.trash_files(conn, cfg, file_ids, "duplicate", batch, kept))
        except Exception as exc:   # noqa: BLE001 — 잠김으로 기록을 마치지 못하면 이 묶음의 사본을 되돌리고 안전 중단
            moved_now = {r[0] for r in conn.execute(
                "SELECT photo_id FROM photo_trash WHERE batch = ? AND restored_at IS NULL", (batch,))}
            put_back = _restore_drops(conn, cfg, batch, [d["drop_id"] for d in chunk if d["drop_id"] in moved_now])
            out["skipped"].append({"reason": f"DB 잠김으로 파일 이동을 마치지 못해 되돌림 {put_back}장 ({exc})"})
            print(f"[!] 파일 이동 중 DB 오류로 이 묶음 {put_back}장을 되돌렸습니다: {type(exc).__name__}: {exc}",
                  flush=True)
            if not isinstance(exc, sqlite3.Error):
                raise
            break
        out["skipped"] += [{"path": p, "reason": r} for p, r in res["skipped"]]
        moved = {r[0] for r in conn.execute(
            "SELECT photo_id FROM photo_trash WHERE batch = ? AND restored_at IS NULL", (batch,))}
        moved_in_chunk = [d for d in chunk if d["drop_id"] in moved]
        failed = None
        relocated_keeps = set()      # 이번 실행에서 이미 위치 이동한 남길 사진
        item_relocs = []             # (첫 항목 순번, relocation_id) — 실패한 항목부터 되돌리기 위해
        for i, d in enumerate(moved_in_chunk):
            keep_id, drop_id = d["keep_id"], d["drop_id"]
            extra_note = None
            reloc = d.get("relocate") or None
            try:
                if reloc and keep_id not in relocated_keeps:
                    # 3원칙: 화질 좋은 이미지(A)를 위치 좋은 폴더(B)로 옮겨 남깁니다 — B 옛 파일은 이미 휴지통
                    loc_sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (reloc.get("location_id"),)).fetchone()
                    try:
                        reloc_res = pix.relocate_file(
                            conn, cfg, reloc["keep_file_id"], reloc["to_rel"], actor=actor, batch=batch,
                            keep_photo_id=keep_id, keep_sha256=d["keep_sha"], drop_photo_id=reloc.get("location_id"),
                            drop_sha256=loc_sha[0] if loc_sha else None,
                            detail=f"이미지 위치 이동: {reloc['from_rel']} → {reloc['to_rel']} (위치 좋은 폴더로)")
                    except ValueError as exc:
                        out["skipped"].append({"keep_id": keep_id, "drop_id": drop_id,
                                               "reason": f"이미지 위치 이동을 하지 못했습니다: {exc}"})
                        extra_note = f"위치 이동 보류: {exc}"
                    else:
                        relocated_keeps.add(keep_id)
                        if reloc_res.get("relocation_id"):
                            item_relocs.append((i, reloc_res["relocation_id"]))
                        out["relocated"].append({"keep_id": keep_id, "from_rel": reloc["from_rel"],
                                                 "to_rel": reloc["to_rel"], "location_id": reloc.get("location_id")})
                        extra_note = f"이미지 이동: {reloc['from_rel']} → {reloc['to_rel']}"
                copied = _write(conn, lambda d=d, extra_note=extra_note: finish_item(batch, d, extra_note))
            except Exception as exc:   # noqa: BLE001 — 잠김(OperationalError)이면 이 묶음을 되돌리고 안전 중단
                failed = exc
                for idx, rid in reversed(item_relocs):    # 이 항목부터 새로 옮긴 이미지를 먼저 원래 자리로 되돌립니다
                    if idx >= i:
                        try:
                            pix.undo_relocation(conn, cfg, rid, actor=actor)
                        except Exception:   # noqa: BLE001
                            pass
                put_back = _restore_drops(conn, cfg, batch, [x["drop_id"] for x in moved_in_chunk[i:]])
                out["skipped"].append({"keep_id": keep_id, "drop_id": drop_id,
                                       "reason": f"DB 잠김으로 이관·기록을 마치지 못해 되돌림 {put_back}장 ({exc})"})
                print(f"[!] #{drop_id} 이관·기록 실패로 이 묶음 {put_back}장을 되돌렸습니다: {type(exc).__name__}: {exc}",
                      flush=True)
                if not isinstance(exc, sqlite3.Error):
                    raise
                break
            out["moved"] += 1
            out["carried"] += copied
            out["done"].append({"keep_id": keep_id, "drop_id": drop_id, "rule": d["rule"], "carried": copied})
        if failed is not None:
            left = len(ready) - (start + len(chunk))
            if left:
                print(f"[!] DB 잠김으로 자동 정리를 여기서 멈춥니다 ({left}건은 다음 실행에서 이어서)", flush=True)
            break
    return out


def record_conflicts(conn, plan, *, now=None):
    """자동으로 못 한 충돌·애매한 쌍을 관리자 알림용(photo_auto_log: auto_dedupe_conflict)으로 남깁니다.
    같은 쌍·같은 사유는 NOTICE_DAYS 안에 한 번만 남깁니다."""
    conflicts = plan.get("conflict") or []
    if not conflicts:
        return 0
    now_dt = now or datetime.now(timezone.utc)
    since = (now_dt - timedelta(days=NOTICE_DAYS)).isoformat()
    seen = set()
    try:
        for r in conn.execute("SELECT detail FROM photo_auto_log WHERE action = ? AND created_at >= ?",
                              (CONFLICT_ACTION, since)):
            m = _PAIR_RE.match(r["detail"] or "")
            if m:
                seen.add((m.group(1), m.group(2), (r["detail"] or "").split("): ", 1)[-1]))
    except Exception:   # noqa: BLE001 — 예전 DB 에 표가 없으면 새로 남깁니다
        seen = set()
    entries = []
    for c in conflicts:
        ids = list(c.get("ids") or [])
        if not ids or c.get("private"):
            continue
        a = ids[0]
        b = ids[1] if len(ids) > 1 else ids[0]
        reasons = "; ".join(c.get("reasons") or []) or "확인 필요"
        if a > b:
            a, b = b, a
        key = (str(a), str(b), reasons)
        if key in seen:
            continue
        seen.add(key)
        entries.append((CONFLICT_ACTION, c.get("keep_id", ids[0]), None,
                        f"#{a} ↔ #{b}", f"#{a} ↔ #{b} ({c.get('kind') or KIND_MIXED}): {reasons}"))
    if not entries:
        return 0
    payload = [(e[0], e[1], e[2], e[3], e[4]) for e in entries]
    _write(conn, lambda: pix.record_auto_log_many(conn, payload, created_at=now_dt.isoformat()))
    return len(entries)


def open_conflicts(conn, now=None, days=NOTICE_DAYS):
    """아직 둘 다 살아 있는(민감·숨김 제외) 자동 정리 보류 쌍 수와 마지막 기록 번호, HEIC·JPG / 크기 다른 사본 분류."""
    now_dt = now or datetime.now(timezone.utc)
    since = (now_dt - timedelta(days=days)).isoformat()
    out = {"count": 0, "heic": 0, "other": 0, "last_id": 0}
    try:
        rows = conn.execute(
            "SELECT id, detail FROM photo_auto_log WHERE action = ? AND created_at >= ? ORDER BY id",
            (CONFLICT_ACTION, since)).fetchall()
    except Exception:   # noqa: BLE001
        return out
    pairs = []
    for r in rows:
        m = _PAIR_RE.match(r["detail"] or "")
        if m:
            pairs.append((int(m.group(1)), int(m.group(2)), m.group(3), r["id"]))
            out["last_id"] = max(out["last_id"], r["id"])
    if not pairs:
        return out
    ids = {i for a, b, _k, _rid in pairs for i in (a, b)}
    alive = {}
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
                f"""SELECT p.id, p.sha256, COALESCE(f.sensitive, 0) AS sensitive, COALESCE(f.hidden, 0) AS hidden
                    FROM photos p LEFT JOIN photo_flags f ON f.sha256 = p.sha256
                    WHERE p.id IN ({marks})
                      AND EXISTS (SELECT 1 FROM photo_files pf WHERE pf.photo_id = p.id AND pf.missing = 0)""", chunk):
            if not r["sensitive"] and not r["hidden"]:
                alive[r["id"]] = True
    seen = set()
    for a, b, kind, _rid in pairs:
        if a not in alive or b not in alive:
            continue
        key = frozenset((a, b))
        if key in seen:
            continue
        seen.add(key)
        out["count"] += 1
        if kind == KIND_HEIC:
            out["heic"] += 1
        else:
            out["other"] += 1
    return out


def after_scan(conn, cfg, budget=None):
    """스캔 끝에 부릅니다 (photo_index.find_same_copies_after_scan). config photo_index.auto_dedupe 가 참일 때만 돕니다.
    budget 이 없으면 config photo_index.auto_dedupe_budget → 기본 AUTO_DEDUPE_BUDGET(600초).
    예전 120초로는 대기 중인 HEIC·사본 짝 비교가 다음 날 04:30 스캔으로 밀렸습니다."""
    if not cfg.get("auto_dedupe"):
        return None
    if disk_detach.active():   # 💾 디스크 분리 준비 중
        return None
    if budget is None:
        budget = cfg.get("auto_dedupe_budget") or AUTO_DEDUPE_BUDGET
    plan = build_plan(conn, cfg, budget=float(budget))
    if disk_detach.active():   # 그림 비교 도중 분리 준비가 시작됐으면 파일을 옮기지 않습니다
        return {"auto": 0, "moved": 0, "conflict": 0, "conflict_logged": 0,
                "pending": plan.get("pending", 0), "compared": plan.get("compared", 0)}
    res = apply_plan(conn, cfg, plan) if plan["auto"] else {"moved": 0, "carried": []}
    n_conf = record_conflicts(conn, plan)
    return {"auto": len(plan["auto"]), "moved": res.get("moved", 0), "conflict": len(plan["conflict"]),
            "conflict_logged": n_conf, "pending": plan["pending"], "compared": plan["compared"]}


# ---------------------------------------------------------------- CLI

def _fmt_photos(conn, ids):
    out = []
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
                f"""SELECT p.id, p.format, p.width, p.height, p.taken_at,
                           (SELECT rel_path FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0 ORDER BY f.id LIMIT 1) AS rel
                    FROM photos p WHERE p.id IN ({marks})""", chunk):
            out.append(dict(r))
    return out


def _print_plan(conn, plan, show=20):
    auto = plan["auto"]
    by_rule = {HEIC_RULE: 0, ORIGINAL_RULE: 0, SAME_RULE: 0, RECOMP_RULE: 0, ROTATED_RULE: 0}
    for d in auto:
        by_rule[d["rule"]] = by_rule.get(d["rule"], 0) + 1
    conf = plan["conflict"]
    heic_conf = sum(1 for c in conf if c.get("kind") == KIND_HEIC)
    other_conf = len(conf) - heic_conf
    print("=" * 70)
    print("♻️ 자동 중복 정리 — DRY-RUN (파일을 옮기지 않았습니다)")
    print(f"  자동 처리 대상      : {len(auto)}건  (HEIC 원본 유지 {by_rule[HEIC_RULE]}건 · 크기 다른 사본 정리 {by_rule[ORIGINAL_RULE]}건 · "
          f"크기 같은 사본 정리 {by_rule[SAME_RULE]}건 · 재압축 JPG 사본 정리 {by_rule[RECOMP_RULE]}건 · 회전 사본 정리 {by_rule[ROTATED_RULE]}건)")
    print(f"  확인 필요(충돌)     : {len(conf)}건  (HEIC·JPG {heic_conf}건 · 그 밖 {other_conf}건) → 관리자 알림 대상")
    print(f"  그림 비교 대기      : {plan['pending']}쌍 (다음 실행에서 이어서)")
    print(f"  중복 아님(건너뜀)   : {plan['skipped']}쌍")
    print(f"  이번에 비교한 쌍    : {plan['compared']}쌍 · {plan['secs']}초")
    if auto:
        print("\n[자동 처리 대상]" + (f" (앞 {show}건)" if len(auto) > show else ""))
        info = {r["id"]: r for r in _fmt_photos(conn, [i for d in auto for i in (d["keep_id"], d["drop_id"])])}
        portable = [d for d in auto if d.get("relocate")]
        if portable:
            print(f"\n[이미지 이동 — 화질 좋은 이미지를 위치 좋은 폴더로] {len(portable)}건")
            for d in portable[:show]:
                r = d["relocate"]
                print(f"  - 유지 #{d['keep_id']} 이미지: {r['from_rel']} → {r['to_rel']} (위치 사진 #{r.get('location_id')})")
        for d in auto[:show]:
            k, p = info.get(d["keep_id"], {}), info.get(d["drop_id"], {})
            print(f"  - 유지 #{d['keep_id']} {k.get('rel')} ({k.get('format')} {k.get('width')}×{k.get('height')} {k.get('taken_at') or '날짜없음'})")
            print(f"    정리 #{d['drop_id']} {p.get('rel')} ({p.get('format')} {p.get('width')}×{p.get('height')} {p.get('taken_at') or '날짜없음'}) — {d['reason']}")
            if d.get("relocate"):
                r = d["relocate"]
                print(f"    ↪ 이미지 이동: {r['from_rel']} → {r['to_rel']} (위치: #{r.get('location_id')} 사진의 폴더)")
    if conf:
        print("\n[확인 필요 — 자동 정리 보류]" + (f" (앞 {show}건)" if len(conf) > show else ""))
        ids = [i for c in conf[:show] for i in (c.get("ids") or [])]
        info = {r["id"]: r for r in _fmt_photos(conn, ids)}
        for c in conf[:show]:
            ids2 = c.get("ids") or []
            parts = [f"#{i} {info.get(i, {}).get('rel')} ({info.get(i, {}).get('format')} {info.get(i, {}).get('width')}×{info.get(i, {}).get('height')})" for i in ids2[:4]]
            print(f"  - {' ↔ '.join(parts)} [{c.get('kind')}]")
            print(f"    이유: {'; '.join(c.get('reasons') or [])}")
    print("=" * 70)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "apply"):
        sp = sub.add_parser(name)
        sp.add_argument("--budget", type=float, default=900.0, help="그림 비교(compare_images)에 쓸 최대 시간(초)")
        sp.add_argument("--json", action="store_true", help="요약만 JSON 으로 출력")
        sp.add_argument("--show", type=int, default=20, help="목록에 보여 줄 건수")
        if name == "apply":
            sp.add_argument("--yes", action="store_true", help="실제로 휴지통으로 옮깁니다 (없으면 plan 과 같음)")
    args = parser.parse_args(argv)

    cfg = pix.load_config()
    conn = pix.connect(cfg["db_path"])
    try:
        plan = build_plan(conn, cfg, budget=args.budget)
        if args.json:
            summary = {"auto": len(plan["auto"]), "conflict": len(plan["conflict"]),
                       "heic_auto": sum(1 for d in plan["auto"] if d["rule"] == HEIC_RULE),
                       "original_auto": sum(1 for d in plan["auto"] if d["rule"] == ORIGINAL_RULE),
                       "same_auto": sum(1 for d in plan["auto"] if d["rule"] == SAME_RULE),
                       "recomp_auto": sum(1 for d in plan["auto"] if d["rule"] == RECOMP_RULE),
                       "rotated_auto": sum(1 for d in plan["auto"] if d["rule"] == ROTATED_RULE),
                       "relocate_auto": sum(1 for d in plan["auto"] if d.get("relocate")),
                       "heic_conflict": sum(1 for c in plan["conflict"] if c.get("kind") == KIND_HEIC),
                       "other_conflict": sum(1 for c in plan["conflict"] if c.get("kind") != KIND_HEIC),
                       "pending": plan["pending"], "skipped": plan["skipped"], "compared": plan["compared"],
                       "secs": plan["secs"]}
            print(json.dumps(summary, ensure_ascii=False))
        else:
            _print_plan(conn, plan, show=args.show)
        if args.cmd == "apply" and getattr(args, "yes", False):
            res = apply_plan(conn, cfg, plan)
            n_conf = record_conflicts(conn, plan)
            print(f"[+] 자동 정리 실행: {res['moved']}장 휴지통 · 배치 {res['batch']} · 충돌 알림 기록 {n_conf}건")
            if res.get("skipped"):
                print(f"[!] 옮기지 못한 항목 {len(res['skipped'])}건")
                for s in res["skipped"][:10]:
                    print(f"    - {s.get('path') or s.get('drop_id') or '묶음'} — {s.get('reason')}")
        elif args.cmd == "apply":
            print("[i] --yes 가 없어 실행하지 않았습니다 (dry-run 과 같음).")
        return 0
    except sqlite3.OperationalError as exc:
        print(f"[!] 사진 DB 가 잠겨 있어 마치지 못했습니다: {exc} — 잠시 후 다시 실행하세요.", flush=True)
        return 2
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
