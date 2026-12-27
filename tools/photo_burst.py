#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎞 연속으로 찍은 비슷한 사진 묶음 찾기 · 촬영 순서대로 움직이는 GIF 만들기.

'비슷한 사진'(pHash 거리)만으로는 어둡거나 흐린 사진들이 서로 다른 날 찍은 다른 사진인데도 한 묶음이 됩니다
(무늬가 거의 없어 해시가 다 비슷해짐). 그래서 여기서는 다음을 모두 만족하는 쌍만 연속 촬영으로 봅니다.

1. 촬영 시각이 초 단위까지 있고, 두 사진의 간격이 max_gap 초 이내 (날짜만 있거나 촬영일이 없으면 제외)
2. 같은 카메라
3. pHash 거리 ≤ max_distance
4. 어둡거나 흐린 사진(is_weak)이 끼면: 간격 ≤ WEAK_MAX_GAP 초, pHash ≤ WEAK_MAX_DISTANCE, dHash ≤ WEAK_MAX_DHASH

다만 몇 초 사이에 찍은 사진은 피사체나 손이 움직여 덜 비슷해도 같은 장면이므로, 간격이 짧을수록 3·4번 대신
더 느슨한 거리(NEAR_TIERS)를 씁니다. 시각이 가깝다는 증거가 있어 어두운 사진에도 똑같이 적용합니다.

크기만 줄인 사본처럼 같은 컷인 사진은 GIF 프레임이 될 수 없으므로 화소 수가 많은 한 장만 묶음에 넣습니다.
"""

import json
import os
import re
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import photo_index as pix

DEFAULT_MAX_GAP = 30          # 초
MAX_GAP_LIMIT = 300
WEAK_BRIGHTNESS = 50          # 평균 밝기(0~255)가 이보다 낮으면 어두운 사진
WEAK_SHARPNESS = 200          # 선명도가 이보다 낮으면 흐린 사진
WEAK_MAX_GAP = 10
WEAK_MAX_DISTANCE = 4
WEAK_MAX_DHASH = 8
# (간격 초, max_distance 에 더할 pHash 거리) — 짧은 간격부터. 기본 max_distance 6 이면 3초 이내 18, 10초 이내 14.
# 실제 사진의 썸네일 상관으로 잰 값: 이 범위 안은 대체로 같은 장면이고, 넘어가면 다른 장면이 빠르게 늘어납니다
NEAR_TIERS = ((3, 12), (10, 8))
NEAR_MAX_DHASH = 20
STRICT_DISTANCE = 4           # max_distance 가 이 이하(거의 같음)면 느슨한 기준을 쓰지 않음
COPY_MAX_DISTANCE = 2         # 같은 시각 + 이 거리 이하 = 같은 컷의 사본 후보

ALIGN_MIN_MATCH = 0.5         # 돌려서 맞출 때 필요한 최소 닮은 정도(상관)와, 그대로 둘 때보다 나아야 하는 정도
ALIGN_MIN_GAIN = 0.2

GIF_MAX_FRAMES = 60
GIF_SIZES = (480, 800, 1200)  # 긴 변 픽셀
GIF_DELAYS = (150, 300, 600)  # 프레임 간격 프리셋: 빠름·보통·느림 (ms)
GIF_MIN_DELAY_MS = 80         # 사진 간격(프레임당 ms) 허용 범위
GIF_MAX_DELAY_MS = 2000
GIF_DEFAULT_DELAY_MS = 300
GIF_NOTE_MARKER = "myAgent 연속 사진 GIF"
GIF_NOTE_MAX = 2000           # photo_flags.note 설명 길이 상한 (photos.NOTE_MAX 와 같음)
# 정말 움직이는(여러 장면) 이미지 포맷 — GIF 재료로 쓸 수 없습니다.
# Pillow 는 MPO(여러 장면을 담는 JPEG 컨테이너)·ARW(RAW)·다중 페이지 TIFF 도 n_frames > 1 로 보고
# is_animated = True 로 만들기 때문에, is_animated 값만으로 막으면 일반 정지 사진이 전부 걸립니다.
# 그래서 is_animated = 1 이어도 이 포맷일 때만 '움직이는 이미지'로 봅니다.
ANIMATED_FORMATS = ("GIF", "WEBP", "PNG")
_ANIMATED_FORMAT_SQL = "(" + ", ".join(f"'{f}'" for f in ANIMATED_FORMATS) + ")"
KST = timezone(timedelta(hours=9))
_BAD_FOLDER_CHARS = re.compile(r'[:*?"<>|\x00-\x1f]')


class BurstError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 실패 사유."""


def is_animated_image(fmt, is_animated):
    """DB 의 format·is_animated 로 '정말 움직이는 이미지(GIF 재료로 못 씀)' 인지 판단합니다.
    MPO·ARW·TIFF 같은 정지 사진은 is_animated = 1 이어도 False 입니다."""
    if fmt is None or str(fmt).strip().upper() not in ANIMATED_FORMATS:
        return False
    try:
        return int(is_animated or 0) > 0
    except (TypeError, ValueError):
        return bool(is_animated)


def can_be_gif_material(media_type, fmt, is_animated):
    """GIF 재료로 쓸 수 있는 정지 사진인지 — 동영상과 진짜 움직이는 이미지(GIF·WEBP·PNG 애니메이션)는 False."""
    return (media_type or "image") == "image" and not is_animated_image(fmt, is_animated)


def parse_frame_ms(value, default=GIF_DEFAULT_DELAY_MS):
    """프레임 간격(ms)을 정수로 검사합니다. 없으면 default, 숫자가 아니거나
    GIF_MIN_DELAY_MS~GIF_MAX_DELAY_MS 밖이면 ValueError."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        raise ValueError("frame_ms 는 숫자여야 합니다")
    ms = int(value)
    if not GIF_MIN_DELAY_MS <= ms <= GIF_MAX_DELAY_MS:
        raise ValueError(f"frame_ms 는 {GIF_MIN_DELAY_MS}~{GIF_MAX_DELAY_MS} 사이여야 합니다")
    return ms


def normalize_output_dir(output_dir):
    """저장 폴더를 매체 루트 기준 상대 경로로 정리합니다.
    None/빈 문자열은 None(기본: 대표 사진과 같은 폴더), '.' 은 ''(매체 최상위).
    절대 경로·드라이브 경로·상위 경로(..)·숨김 폴더(.으로 시작)는 BurstError."""
    if output_dir is None:
        return None
    if not isinstance(output_dir, str):
        raise BurstError("저장 폴더는 문자열이어야 합니다")
    text = output_dir.strip().replace("\\", "/")
    if not text:
        return None
    if text.startswith("/") or text.startswith("~") or re.match(r"^[A-Za-z]:", text):
        raise BurstError("저장 폴더는 매체 안의 상대 경로여야 합니다 (절대 경로 불가)")
    parts = []
    for raw in text.split("/"):
        part = " ".join(raw.split()).strip()
        if not part or part == ".":
            continue
        if part == "..":
            raise BurstError("저장 폴더에 상위 경로(..)를 쓸 수 없습니다")
        if part.startswith("."):
            raise BurstError(f"숨김 폴더는 저장 위치로 쓸 수 없습니다: {part}")
        if _BAD_FOLDER_CHARS.search(part) or len(part.encode("utf-8")) > 240:
            raise BurstError(f"저장 폴더 이름에 쓸 수 없는 문자가 있습니다: {part}")
        parts.append(part)
    return "/".join(parts)


def _kst_stamp():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")


def _limited_names(names, max_chars):
    """파일 이름 목록을 max_chars 안에 들어가게 줄이고, 남은 이름은 '… 외 N장'으로 표시합니다."""
    names = [str(n) for n in names if n]
    full = ", ".join(names)
    if len(full) <= max_chars:
        return full
    kept, used = [], 0
    for i, name in enumerate(names):
        tail = f"… 외 {len(names) - i}장"
        if kept and used + 2 + len(name) + len(tail) > max_chars:
            kept.append(tail)
            break
        kept.append(name)
        used += (2 if used else 0) + len(name)
    else:
        if len(kept) < len(names):
            kept.append(f"… 외 {len(names) - len(kept)}장")
    return ", ".join(kept)


def format_gif_note(meta):
    """새로 만든 GIF 의 photo_flags.note 에 남길 메타데이터 글.
    meta: created_at, originals(파일명 목록), keep_name, trashed(목록), delay_ms, frames,
          width, height, loop, original_bytes, gif_bytes, output_dir(매체 루트 기준 상대 폴더, 없으면 생략)"""
    lines = [
        f"🎞 {GIF_NOTE_MARKER} · {meta['created_at']}",
        f"원본({meta['frames']}장): {_limited_names(meta.get('originals') or [], 800)}",
        f"대표: {meta.get('keep_name') or ''}",
    ]
    if meta.get("trashed"):
        lines.append(f"정리함 이동({len(meta['trashed'])}장): {_limited_names(meta['trashed'], 800)}")
    if meta.get("output_dir") is not None:
        lines.append(f"저장 폴더: {meta['output_dir'] or '최상위'}")
    loop = meta.get("loop") or 0
    loop_text = "무한 반복" if loop == 0 else f"{loop}회 반복"
    ms = int(meta["delay_ms"])
    lines.append(f"프레임: {meta['frames']}장 · {ms / 1000:.2f}초({ms}ms) · {loop_text} · {meta['width']}×{meta['height']}")
    if meta.get("enhanced"):
        lines.append(f"보정본: {int(meta['enhanced'])}장 사용 (✨ 자동 보정 캐시 · 나머지 {int(meta['frames']) - int(meta['enhanced'])}장은 원본)")
    lines.append(f"용량: 원본 {int(meta.get('original_bytes') or 0):,} B → GIF {int(meta.get('gif_bytes') or 0):,} B")
    note = "\n".join(lines)
    if len(note) > GIF_NOTE_MAX:
        note = note[:GIF_NOTE_MAX - 1].rstrip() + "…"
    return note


def format_gif_history_detail(meta, note):
    """photo_history(gif_created) detail — 한 줄로 이어 붙인 같은 메타데이터."""
    return note.replace("\n", " · ")


def shot_time(taken_at):
    """촬영 시각(현지 시각, 시간대 표시는 뗌). 날짜만 있거나 읽을 수 없으면 None."""
    if not taken_at or len(taken_at) <= 10:
        return None
    try:
        return datetime.fromisoformat(taken_at).replace(tzinfo=None)
    except ValueError:
        return None


def _subsec(exif_json):
    """EXIF 의 1초 미만 촬영 시각 ('045' → 0.045). 없으면 None."""
    if not exif_json or "SubsecTimeOriginal" not in exif_json:
        return None
    try:
        digits = str(json.loads(exif_json).get("SubsecTimeOriginal") or "").strip()
    except (ValueError, AttributeError):
        return None
    return float(f"0.{digits}") if digits.isascii() and digits.isdigit() else None


def is_weak(photo):
    """어둡거나 흐려서 pHash 를 그대로 믿기 어려운 사진."""
    b, s = photo["brightness"], photo["sharpness"]
    return (b is not None and b < WEAK_BRIGHTNESS) or (s is not None and s < WEAK_SHARPNESS)


def _hamming(a, b):
    if not a or not b:
        return 64
    return (int(a, 16) ^ int(b, 16)).bit_count()


def _gap(a, b):
    """두 사진의 촬영 간격(초). 1초 미만 값은 둘 다 있을 때만 씁니다."""
    sec = (a["time"] - b["time"]).total_seconds()
    if a["subsec"] is not None and b["subsec"] is not None:
        sec += a["subsec"] - b["subsec"]
    return abs(sec)


def is_burst_pair(a, b, distance, max_distance, max_gap):
    if a["camera_model"] != b["camera_model"]:
        return False
    if is_weak(a) or is_weak(b):
        max_gap = min(max_gap, WEAK_MAX_GAP)
        if distance > WEAK_MAX_DISTANCE or _hamming(a["dhash"], b["dhash"]) > WEAK_MAX_DHASH:
            return False
    return distance <= max_distance and _gap(a, b) <= max_gap


def is_near_pair(a, b, max_distance, max_gap):
    """몇 초 사이에 찍어서 덜 비슷해도 같은 장면으로 볼 쌍인지. 같은 카메라 사진끼리만 부릅니다."""
    if max_distance <= STRICT_DISTANCE:
        return False
    gap = _gap(a, b)
    if gap > max_gap:
        return False
    if a["time"] == b["time"]:
        # 같은 순간의 사진이면 연속 촬영이 아니라 잘라 내거나 편집한 사본
        if a["subsec"] is not None and a["subsec"] == b["subsec"]:
            return False
        if (a["width"], a["height"]) != (b["width"], b["height"]):
            return False
    bonus = next((extra for limit, extra in NEAR_TIERS if gap <= limit), None)
    return (bonus is not None and _hamming(a["phash"], b["phash"]) <= max_distance + bonus
            and _hamming(a["dhash"], b["dhash"]) <= NEAR_MAX_DHASH)


def is_same_shot(a, b, distance):
    """연속 촬영이 아니라 같은 컷의 사본(크기 줄임·다시 저장)인지."""
    if a["time"] != b["time"] or distance > COPY_MAX_DISTANCE:
        return False
    if a["subsec"] is not None and b["subsec"] is not None:
        return a["subsec"] == b["subsec"]
    if (a["width"], a["height"]) != (b["width"], b["height"]):
        return True
    return _hamming(a["dhash"], b["dhash"]) <= 1


def _pixels(p):
    return (p["width"] or 0) * (p["height"] or 0)


def _order_key(p):
    # 같은 초에 여러 장이면 1초 미만 값 → 파일 이름 자연 숫자 순 (IMG_99 < IMG_100, IMG_4664 → IMG_4665_1)
    return (p["time"], p["subsec"] or 0.0, pix.natural_key(p["file_name"]), p["id"])


def burst_groups(conn, max_distance=6, max_gap=DEFAULT_MAX_GAP, allowed_ids=None):
    """연속 촬영 묶음 목록 (최근 것부터). [{"ids": [촬영 순서대로], "copies": 사본이라 뺀 수, "seconds": 전체 길이,
    "loose": 촬영 시각이 가까워 덜 비슷한데도 묶인 사진이 있는지}]"""
    if (not conn.execute("SELECT 1 FROM photo_similar_pairs LIMIT 1").fetchone()
            and conn.execute("SELECT 1 FROM photos WHERE phash IS NOT NULL LIMIT 1").fetchone()):
        pix.compute_similar_pairs(conn)
    photos = {}
    for r in conn.execute(
            f"""SELECT p.id, p.taken_at, p.camera_model, p.width, p.height, p.brightness, p.sharpness, p.phash, p.dhash, p.exif_json,
                      (SELECT MIN(f.file_name) FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0) AS file_name
               FROM photos p WHERE p.phash IS NOT NULL AND COALESCE(p.media_type, 'image') = 'image'
                 AND (COALESCE(p.is_animated, 0) = 0 OR UPPER(COALESCE(p.format, '')) NOT IN {_ANIMATED_FORMAT_SQL})
                 AND length(p.taken_at) > 10
                 AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)"""):
        time = shot_time(r["taken_at"])
        if time is None or (allowed_ids is not None and r["id"] not in allowed_ids):
            continue
        p = {k: r[k] for k in r.keys() if k != "exif_json"}
        p.update(time=time, subsec=_subsec(r["exif_json"]))
        photos[r["id"]] = p

    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    dropped = set()
    links = []
    for a, b, distance in conn.execute("SELECT a, b, distance FROM photo_similar_pairs WHERE distance <= ?",
                                       (max_distance,)):
        pa, pb = photos.get(a), photos.get(b)
        if pa is None or pb is None:
            continue
        same_shot = is_same_shot(pa, pb, distance)
        if same_shot:
            dropped.add(min(pa, pb, key=lambda p: (_pixels(p), -p["id"]))["id"])
        if same_shot or is_burst_pair(pa, pb, distance, max_distance, max_gap):
            links.append((a, b))
    for a, b in links:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    # 여기까지의 묶음에 시각이 가까운 사진을 더 이어 붙입니다 (사본으로 뺀 사진은 다리가 되지 않게 제외)
    strict_root = {pid: find(pid) for pid in list(parent)}
    by_camera = defaultdict(list)
    for p in photos.values():
        if p["id"] not in dropped:
            by_camera[p["camera_model"]].append(p)
    window = NEAR_TIERS[-1][0]
    for shots in by_camera.values():
        shots.sort(key=_order_key)
        for i, a in enumerate(shots):
            for b in shots[i + 1:]:
                if (b["time"] - a["time"]).total_seconds() > window:
                    break
                if is_near_pair(a, b, max_distance, max_gap):
                    ra, rb = find(a["id"]), find(b["id"])
                    if ra != rb:
                        parent[ra] = rb
    members = defaultdict(list)
    for pid in list(parent):
        members[find(pid)].append(photos[pid])
    groups = []
    for ps in members.values():
        frames = sorted((p for p in ps if p["id"] not in dropped), key=_order_key)
        if len(frames) < 2:
            continue
        groups.append({"ids": [p["id"] for p in frames], "copies": len(ps) - len(frames),
                       "seconds": round((frames[-1]["time"] - frames[0]["time"]).total_seconds()),
                       "loose": len({strict_root.get(p["id"], p["id"]) for p in frames}) > 1,
                       "start": frames[0]["time"]})
    groups.sort(key=lambda g: g["start"], reverse=True)
    return groups


class _Links:
    """사진 id 묶음 (union-find)."""

    def __init__(self):
        self.parent = {}

    def find(self, x):
        while self.parent.setdefault(x, x) != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def join(self, a, b):
        self.parent[self.find(a)] = self.find(b)


def cleanup_groups(conn, max_distance=6, max_gap=DEFAULT_MAX_GAP, allowed_ids=None):
    """비슷한 사진 정리 화면의 묶음 (최근 것부터). 연속 촬영 묶음과 그 밖의 비슷한 사진을 겹치지 않게 모읍니다.

    [{"burst": 연속 촬영인지, "ids": 사진 (연속 촬영이면 GIF 장면, 촬영 순서대로), "extra": 연속 촬영에 딸린 비슷한 사진,
      "far": extra 가운데 연속 촬영과 다른 날(또는 모르는 날) 찍은 사진, "days": 찍은 날짜 수, "seconds", "loose"}]
    사진 한 장은 한 묶음에만 들어갑니다. 연속 촬영 묶음을 먼저 만들고, 나머지는 가장 비슷한 쌍부터 이어 붙이되
    서로 다른 연속 촬영 묶음은 합치지 않습니다."""
    live = {r["id"]: r["taken_at"] or "" for r in conn.execute(
        """SELECT p.id, p.taken_at FROM photos p
           WHERE EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)""")}
    if allowed_ids is not None:
        live = {pid: t for pid, t in live.items() if pid in allowed_ids}
    bursts = burst_groups(conn, max_distance, max_gap, live.keys())
    links, burst_at = _Links(), {}
    for b in bursts:
        for pid in b["ids"][1:]:
            links.join(pid, b["ids"][0])
        burst_at[links.find(b["ids"][0])] = b
    for a, b in conn.execute("SELECT a, b FROM photo_similar_pairs WHERE distance <= ? ORDER BY distance, a, b", (max_distance,)):
        if a not in live or b not in live:
            continue
        ra, rb = links.find(a), links.find(b)
        if ra == rb or (ra in burst_at and rb in burst_at):
            continue
        if ra in burst_at:
            ra, rb = rb, ra
        links.join(ra, rb)   # 연속 촬영 묶음 쪽이 항상 대표로 남습니다
    members = defaultdict(list)
    for pid in list(links.parent):
        members[links.find(pid)].append(pid)
    out = []
    for root, pids in members.items():
        burst = burst_at.get(root)
        pids.sort(key=lambda pid: (live[pid] == "", live[pid], pid))
        ids = burst["ids"] if burst else pids
        frames = set(ids)
        extra = [pid for pid in pids if pid not in frames]
        days = {live[pid][:10] for pid in ids}
        out.append({"burst": burst is not None, "ids": ids, "extra": extra,
                    "far": [pid for pid in extra if live[pid][:10] not in days],
                    "days": len(days), "seconds": burst["seconds"] if burst else None,
                    "loose": bool(burst and burst["loose"]), "latest": max(live[pid] for pid in ids)})
    out.sort(key=lambda g: (g["latest"], g["ids"][0]), reverse=True)
    return out


def unlinked_photos(conn, keep_id, ids, max_distance=6, max_gap=DEFAULT_MAX_GAP):
    """ids 가운데 keep_id 와 비슷하지도, 이어서 찍지도 않은 사진 (정리할 사진이 맞는지 확인용).
    화면의 묶음은 보기 설정에 따라 달라지므로 그보다 넓게 봅니다."""
    links = _Links()
    for a, b in conn.execute("SELECT a, b FROM photo_similar_pairs"):
        links.join(a, b)

    def outside():
        root = links.find(keep_id)
        return [pid for pid in ids if links.find(pid) != root]

    if outside():   # 덜 비슷해도 몇 초 사이에 찍어 묶인 사진까지 봅니다 (느려서 필요할 때만)
        for g in burst_groups(conn, max_distance, max_gap):
            for pid in g["ids"][1:]:
                links.join(pid, g["ids"][0])
    return outside()


def _tone(img):
    """방향 비교용 작은 회색조 배열 (평균 0, 크기 1). 무늬가 없으면 None."""
    import numpy as np
    a = np.asarray(img.convert("L").resize((48, 48)), dtype=np.float32)
    a = a - a.mean()
    norm = float(np.sqrt((a * a).sum()))
    return a / norm if norm > 48 else None   # 픽셀당 표준편차 1 이하면 방향을 알 수 없음


def turn_to_match(ref, img):
    """img 를 ref 와 같은 방향으로 만들려면 시계 방향으로 더 돌릴 각도(0/90/180/270).
    돌린 쪽이 뚜렷하게 더 닮았을 때만 돌립니다 (애매하면 0)."""
    import numpy as np
    a, b = _tone(ref), _tone(img)
    if a is None or b is None:
        return 0
    scores = {turn: float((a * np.rot90(b, -turn // 90)).sum()) for turn in (0, 90, 180, 270)}
    best = max(scores, key=scores.get)
    return best if scores[best] >= ALIGN_MIN_MATCH and scores[best] - scores[0] >= ALIGN_MIN_GAIN else 0


def align_turns(images, keep):
    """대표 사진(images[keep]) 방향에 맞추는 각도 목록. 대표에서 앞뒤로 나가며 이미 맞춘 옆 사진과 비교합니다."""
    turns = [0] * len(images)
    for step in (1, -1):
        ref = images[keep]
        i = keep + step
        while 0 <= i < len(images):
            turns[i] = turn_to_match(ref, images[i])
            ref = images[i].rotate(-turns[i], expand=True) if turns[i] else images[i]
            i += step
    return turns


def make_gif(frames, dest, size=800, delay_ms=300, keep=0):
    """frames: [(원본 경로, 보기 회전 각도)] 또는 [(이미 회전이 반영된 경로, 0, True)] 를 순서대로 담은 반복 재생 GIF 를 dest 에 만듭니다.
    세 번째 값이 True 인 프레임(✨ 자동 보정 캐시 — prepare_source 가 이미 보기 회전을 반영해 저장)은 회전을 다시 돌리지 않습니다.
    방향과 크기는 대표 사진(frames[keep])에 맞추고, 그래도 비율이 다른 사진은 검은 여백을 둡니다."""
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    shots = []
    for frame in frames:
        src = frame[0]
        rotation = frame[1]
        already_rotated = bool(frame[2]) if len(frame) > 2 else False
        # RAW(ARW 등)는 짝 JPG 또는 내장 미리보기 JPEG 으로 엽니다. MPO 는 첫 번째 대표 장면만 씁니다
        with pix.open_image_for_read(src) as img:
            img.draft("RGB", (size, size))
            img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((size, size), Image.LANCZOS)
        # 보정본은 회전이 이미 반영되어 있으므로 여기서 또 돌리지 않습니다 (중복 회전 방지)
        shots.append(img.rotate(-rotation, expand=True) if (rotation and not already_rotated) else img)
    canvas = shots[keep].size
    images = []
    for img, turn in zip(shots, align_turns(shots, keep)):
        if turn:
            img = img.rotate(-turn, expand=True)
        if img.size != canvas:
            if abs(img.width / img.height - canvas[0] / canvas[1]) < 0.02:
                img = img.resize(canvas, Image.LANCZOS)
            else:
                img = ImageOps.pad(img, canvas, Image.LANCZOS, color=(0, 0, 0))
        images.append(img.quantize(256, dither=Image.Dither.FLOYDSTEINBERG))
    images[0].save(dest, "GIF", save_all=True, append_images=images[1:], duration=delay_ms, loop=0)
    with Image.open(dest) as check:   # 원본을 정리하기 전에 끝까지 읽히는지 확인
        if getattr(check, "n_frames", 1) < 2:
            raise BurstError("사진들이 모두 똑같아 움직이는 GIF 를 만들 수 없습니다")
        for i in range(check.n_frames):
            check.seek(i)
            check.load()
        return {"width": check.size[0], "height": check.size[1], "frames": check.n_frames,
                "loop": 0, "delay_ms": int(delay_ms)}


def _publish(tmp, folder, stem):
    """tmp 를 folder/stem.gif 로 옮깁니다. 이미 있는 이름은 덮어쓰지 않고 _2, _3 … 을 붙입니다."""
    for n in range(1, 1000):
        dest = folder / f"{stem}{'' if n == 1 else f'_{n}'}.gif"
        try:
            os.close(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        except FileExistsError:
            continue
        os.replace(tmp, dest)
        return dest
    raise BurstError("같은 이름의 GIF 가 너무 많습니다")


def _common_tags(conn, shas):
    """모든 프레임에 똑같이 붙은 태그만 (일부 사진에만 있는 태그로 GIF 의 공개 범위가 넓어지지 않게)."""
    marks = ",".join("?" * len(shas))
    return conn.execute(f"""SELECT tag, MAX(source) AS source FROM photo_tags
                            WHERE source IN ('ai', 'user') AND sha256 IN ({marks})
                            GROUP BY tag HAVING COUNT(DISTINCT sha256) = ?""", (*shas, len(shas))).fetchall()


def create_burst_gif(conn, cfg, ids, keep_id, sources, size=800, delay_ms=300, actor="대시보드",
                     output_dir=None, frame_ms=None, use_enhanced=True, enhanced_finder=None):
    """ids(촬영 순서)로 GIF 를 만들어 저장하고 색인합니다.

    sources: {photo_id: 원본 경로}. 민감·숨김 사진이 한 장이라도 있으면 GIF 도 민감·숨김으로 지정합니다.
    대표 사진(keep_id)의 촬영 시각(taken_at)을 그대로 승계합니다.
    output_dir: 매체 루트 기준 저장 폴더 (None 이면 대표 사진과 같은 폴더, ''·'.' 이면 매체 최상위).
                절대 경로·상위 경로(..)·숨김 폴더는 거부합니다.
    frame_ms: delay_ms 의 별칭 (프레임 간격 ms, 80~2000). 둘 다 주면 frame_ms 를 씁니다.
    use_enhanced / enhanced_finder: True 이고 enhanced_finder(sha256, rotation) 가 ✨ 자동 보정 캐시 경로를
                돌려주면 그 프레임만 보정본 JPEG(회전이 이미 반영됨)로 넣고, 없는 프레임은 원본+보기 회전으로 넣습니다.
    photo_flags.note 와 photo_history(gif_created) 에 생성 출처·시각, 원본 파일 목록, 대표,
    프레임 수·간격·반복·해상도, 용량 변화를 기록합니다.
    원본 사진은 건드리지 않습니다.
    반환: {"photo_id", "path", "existing", "note", "frame_ms", "output_dir", "width", "height", "frames", "enhanced_frames"}
    """
    if frame_ms is not None:
        delay_ms = frame_ms
    try:
        delay_ms = parse_frame_ms(delay_ms)
    except (TypeError, ValueError):
        raise BurstError(f"프레임 간격은 {GIF_MIN_DELAY_MS}~{GIF_MAX_DELAY_MS}ms 사이여야 합니다")
    rel_dir = normalize_output_dir(output_dir)
    rows = {r["id"]: r for r in conn.execute(
        f"""SELECT p.id, p.sha256, p.taken_at, p.size_bytes, COALESCE(fl.rotation, 0) AS rotation,
                   COALESCE(fl.sensitive, 0) AS sensitive, COALESCE(fl.hidden, 0) AS hidden
            FROM photos p LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
            WHERE p.id IN ({','.join('?' * len(ids))})""", ids)}
    keep_path = Path(sources[keep_id]).resolve()
    medium = root = media_id = None
    for m in cfg["media"]:
        candidate = Path(m["path"]).resolve()
        row = conn.execute("SELECT id FROM media WHERE name = ?", (m["name"],)).fetchone()
        if row and candidate in keep_path.parents:
            medium, root, media_id = m, candidate, row["id"]
            break
    if medium is None:
        raise BurstError("대표 사진이 있는 매체를 찾지 못했습니다")

    if rel_dir is None:
        dest_dir = keep_path.parent   # 기본: 대표 사진과 같은 폴더
        rel_dir = str(dest_dir.relative_to(root))
        if rel_dir == ".":
            rel_dir = ""
    else:
        dest_dir = (root / rel_dir).resolve() if rel_dir else root
        if not (dest_dir == root or root in dest_dir.parents):
            raise BurstError("저장 폴더가 매체 밖을 가리킵니다")
        try:
            if dest_dir.exists() and not dest_dir.is_dir():
                raise BurstError(f"저장 폴더가 파일입니다: {rel_dir}")
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BurstError(f"저장 폴더를 만들지 못했습니다: {exc}")

    first = rows[ids[0]]
    # 임의로 고른 사진(photo_ids) 중 촬영 시각이 있는 사진이 하나도 없으면 파일 이름·수정 시각은 지금 시각으로 둡니다
    started = shot_time(first["taken_at"]) or datetime.now(KST).replace(tzinfo=None)
    # 대표 사진의 촬영 시각을 GIF 에 그대로 승계합니다 (첫 장면 시각이 아니라 대표의 시각)
    keep_taken = rows[keep_id]["taken_at"]
    names = {}
    for r in conn.execute(
            f"""SELECT photo_id, file_name, rel_path FROM photo_files WHERE missing = 0
                AND photo_id IN ({','.join('?' * len(ids))}) ORDER BY id""", ids):
        names.setdefault(r["photo_id"], r["file_name"] or r["rel_path"].rsplit("/", 1)[-1])
    originals = [names.get(i) or Path(sources[i]).name for i in ids]
    keep_name = names.get(keep_id) or Path(sources[keep_id]).name
    original_bytes = sum(int(rows[i]["size_bytes"] or 0) for i in ids)
    tmp = dest_dir / f".burst-{os.getpid()}-{threading.get_ident()}.part"
    dest = None
    enhanced_used = []   # ✨ 자동 보정 캐시로 넣은 프레임 id

    def build_meta(gif_bytes, width, height, gif_rel):
        return {"created_at": _kst_stamp(), "originals": originals, "keep_name": keep_name, "trashed": [],
                "delay_ms": delay_ms, "frames": len(ids), "width": width, "height": height, "loop": 0,
                "original_bytes": original_bytes, "gif_bytes": gif_bytes, "enhanced": len(enhanced_used),
                "output_dir": os.path.dirname(gif_rel)}

    def write_metadata(photo_id, meta, note, sha):
        # 사람이 이미 쓴 설명이 있는 GIF 는 덮지 않고, 비어 있을 때만 메타데이터를 씁니다
        flag = conn.execute("SELECT note FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        if flag is None or not (flag[0] or "").strip():
            conn.execute("""INSERT INTO photo_flags (sha256, note, updated_at) VALUES (?, ?, ?)
                            ON CONFLICT(sha256) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at""",
                         (sha, note, pix.now_iso()))
        pix.record_photo_history(conn, photo_id, "gif_created", actor=actor,
                                 detail=format_gif_history_detail(meta, note), sha256=sha)

    try:
        frames = []
        for i in ids:
            rot = rows[i]["rotation"]
            cache_path = None
            if use_enhanced and enhanced_finder is not None:
                try:
                    cache_path = enhanced_finder(rows[i]["sha256"], rot)
                except Exception:
                    cache_path = None
            if cache_path is not None:
                # 보정본 JPEG 는 prepare_source 가 보기 회전을 이미 반영해 저장했습니다 → 회전을 다시 돌리지 않습니다
                frames.append((cache_path, 0, True))
                enhanced_used.append(i)
            else:
                frames.append((sources[i], rot))
        info = make_gif(frames, tmp, size, delay_ms, keep=ids.index(keep_id))
        sha = pix.sha256_file(tmp)
        same = conn.execute("""SELECT p.id, f.rel_path FROM photos p JOIN photo_files f ON f.photo_id = p.id
                               WHERE p.sha256 = ? AND f.media_id = ? AND f.missing = 0""", (sha, media_id)).fetchone()
        existing = same is not None and (root / same["rel_path"]).is_file()
        # 색인되는 순간부터 가려지도록 표시를 먼저 저장합니다
        if any(rows[i]["sensitive"] for i in ids):
            pix.mark_sensitive(conn, [sha])
        if any(rows[i]["hidden"] for i in ids):
            pix.mark_hidden(conn, [sha])
        conn.commit()
        if existing:
            existing_path = root / same["rel_path"]
            meta = build_meta(existing_path.stat().st_size, info["width"], info["height"], same["rel_path"])
            note = format_gif_note(meta)
            flag = conn.execute("SELECT note FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
            cur_note = ((flag[0] if flag else None) or "").strip()
            if not cur_note:
                def fill_existing():
                    write_metadata(same["id"], meta, note, sha)
                    conn.commit()

                pix.with_db_retry(conn, fill_existing, immediate=True)
                cur_note = note
            return {"photo_id": same["id"], "path": same["rel_path"], "existing": True, "note": cur_note,
                    "frame_ms": delay_ms, "delay_ms": delay_ms, "output_dir": os.path.dirname(same["rel_path"]),
                    "width": info["width"], "height": info["height"], "frames": len(ids),
                    "enhanced_frames": len(enhanced_used)}
        dest = _publish(tmp, dest_dir, f"{started:%Y%m%d_%H%M%S}_연속사진_{len(ids)}장")
        os.utime(dest, (started.timestamp(), started.timestamp()))
        photo_id = pix.index_file_retry(conn, cfg, medium, root, media_id, dest, actor=actor)
        if photo_id is None:
            raise BurstError("만든 GIF 를 사진 목록에 등록하지 못했습니다")
        gif_rel = str(dest.relative_to(root))
        meta = build_meta(dest.stat().st_size, info["width"], info["height"], gif_rel)
        note = format_gif_note(meta)

        def finish():
            # 오래된 사진 자동 숨김 지정(hide_until_year/sensitive_until_year)보다 원본 사진들의 현재 상태를 따릅니다
            if not any(rows[i]["sensitive"] for i in ids):
                pix.unmark_sensitive(conn, [sha])
            if not any(rows[i]["hidden"] for i in ids):
                pix.unmark_hidden(conn, [sha])
            # phash 를 비워 GIF 가 '비슷한 사진' 정리에서 원본 대신 지워지거나 남겨지지 않게 합니다
            conn.execute("UPDATE photos SET taken_at = ?, phash = NULL WHERE id = ?", (keep_taken, photo_id))
            conn.executemany("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                             [(sha, t["tag"], t["source"]) for t in _common_tags(conn, [rows[i]["sha256"] for i in ids])])
            # 대표 사진에 붙인 사용자 태그(source='user')도 안전하게 승계합니다 (중복은 INSERT OR IGNORE)
            keep_user_tags = conn.execute(
                "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'user' ORDER BY rowid",
                (rows[keep_id]["sha256"],)).fetchall()
            conn.executemany("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')",
                             [(sha, t["tag"]) for t in keep_user_tags])
            write_metadata(photo_id, meta, note, sha)
            conn.commit()

        pix.with_db_retry(conn, finish, immediate=True)
        return {"photo_id": photo_id, "path": gif_rel, "existing": False, "note": note,
                "frame_ms": delay_ms, "delay_ms": delay_ms, "output_dir": os.path.dirname(gif_rel),
                "width": info["width"], "height": info["height"], "frames": len(ids),
                "enhanced_frames": len(enhanced_used)}
    except Exception:
        conn.rollback()
        if dest is not None:
            row = conn.execute("SELECT id FROM photo_files WHERE media_id = ? AND rel_path = ?",
                               (media_id, str(dest.relative_to(root)))).fetchone()
            if row is None:   # 색인까지 끝난 GIF 는 남겨 둡니다 (사진 목록과 파일이 어긋나지 않게)
                dest.unlink(missing_ok=True)
        raise
    finally:
        tmp.unlink(missing_ok=True)


def record_gif_cleanup(conn, photo_id, moved_names):
    """GIF 의 photo_flags.note 와 photo_history(gif_created) 에 정리함으로 옮긴 원본 파일 목록을 덧붙입니다.
    실제로 옮긴 파일 이름 목록을 넘기세요. 바뀐 note 를 돌려줍니다 (GIF 가 없으면 None)."""
    moved = [str(n) for n in (moved_names or []) if n]
    if not moved or photo_id is None:
        return None
    row = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (photo_id,)).fetchone()
    if row is None:
        return None
    sha = row[0]
    flag = conn.execute("SELECT note FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
    note = ((flag[0] if flag else None) or "").strip()
    line = f"정리함 이동({len(moved)}장): {_limited_names(moved, 800)}"
    if line in note:
        return note
    note = f"{note}\n{line}".strip() if note else line
    if len(note) > GIF_NOTE_MAX:
        note = note[:GIF_NOTE_MAX - 1].rstrip() + "…"

    def write():
        conn.execute("""INSERT INTO photo_flags (sha256, note, updated_at) VALUES (?, ?, ?)
                        ON CONFLICT(sha256) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at""",
                     (sha, note, pix.now_iso()))
        hist = conn.execute("SELECT id, detail FROM photo_history WHERE photo_id = ? AND event_type = 'gif_created' "
                            "ORDER BY id DESC LIMIT 1", (photo_id,)).fetchone()
        if hist is not None and line not in (hist["detail"] or ""):
            detail = " · ".join(p for p in [(hist["detail"] or "").strip(), line] if p)
            conn.execute("UPDATE photo_history SET detail = ? WHERE id = ?", (detail, hist["id"]))
        conn.commit()

    pix.with_db_retry(conn, write, immediate=True)
    return note
