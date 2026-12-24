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
import threading
from collections import defaultdict
from datetime import datetime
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
GIF_DELAYS = (150, 300, 600)  # 프레임당 밀리초


class BurstError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 실패 사유."""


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
    # 같은 초에 여러 장이면 1초 미만 값 → 파일 이름(카메라 일련번호) 순
    return (p["time"], p["subsec"] or 0.0, p["file_name"] or "", p["id"])


def burst_groups(conn, max_distance=6, max_gap=DEFAULT_MAX_GAP, allowed_ids=None):
    """연속 촬영 묶음 목록 (최근 것부터). [{"ids": [촬영 순서대로], "copies": 사본이라 뺀 수, "seconds": 전체 길이,
    "loose": 촬영 시각이 가까워 덜 비슷한데도 묶인 사진이 있는지}]"""
    if (not conn.execute("SELECT 1 FROM photo_similar_pairs LIMIT 1").fetchone()
            and conn.execute("SELECT 1 FROM photos WHERE phash IS NOT NULL LIMIT 1").fetchone()):
        pix.compute_similar_pairs(conn)
    photos = {}
    for r in conn.execute(
            """SELECT p.id, p.taken_at, p.camera_model, p.width, p.height, p.brightness, p.sharpness, p.phash, p.dhash, p.exif_json,
                      (SELECT MIN(f.file_name) FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0) AS file_name
               FROM photos p WHERE p.phash IS NOT NULL AND COALESCE(p.media_type, 'image') = 'image'
                 AND COALESCE(p.is_animated, 0) = 0 AND length(p.taken_at) > 10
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
    """frames: [(원본 경로, 보기 회전 각도)] 를 순서대로 담은 반복 재생 GIF 를 dest 에 만듭니다.
    방향과 크기는 대표 사진(frames[keep])에 맞추고, 그래도 비율이 다른 사진은 검은 여백을 둡니다."""
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    shots = []
    for src, rotation in frames:
        with Image.open(src) as img:
            img.draft("RGB", (size, size))
            img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((size, size), Image.LANCZOS)
        shots.append(img.rotate(-rotation, expand=True) if rotation else img)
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


def create_burst_gif(conn, cfg, ids, keep_id, sources, size=800, delay_ms=300, actor="대시보드"):
    """ids(촬영 순서)로 GIF 를 만들어 대표 사진(keep_id)과 같은 폴더에 저장하고 색인합니다.

    sources: {photo_id: 원본 경로}. 민감·숨김 사진이 한 장이라도 있으면 GIF 도 민감·숨김으로 지정합니다.
    원본 사진은 건드리지 않습니다. 반환: {"photo_id", "path", "existing"}
    """
    rows = {r["id"]: r for r in conn.execute(
        f"""SELECT p.id, p.sha256, p.taken_at, COALESCE(fl.rotation, 0) AS rotation,
                   COALESCE(fl.sensitive, 0) AS sensitive, COALESCE(fl.hidden, 0) AS hidden
            FROM photos p LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
            WHERE p.id IN ({','.join('?' * len(ids))})""", ids)}
    keep_path = Path(sources[keep_id])
    medium = root = media_id = None
    for m in cfg["media"]:
        candidate = Path(m["path"]).resolve()
        row = conn.execute("SELECT id FROM media WHERE name = ?", (m["name"],)).fetchone()
        if row and candidate in keep_path.parents:
            medium, root, media_id = m, candidate, row["id"]
            break
    if medium is None:
        raise BurstError("대표 사진이 있는 매체를 찾지 못했습니다")

    first = rows[ids[0]]
    started = shot_time(first["taken_at"])
    tmp = keep_path.parent / f".burst-{os.getpid()}-{threading.get_ident()}.part"
    dest = None
    try:
        make_gif([(sources[i], rows[i]["rotation"]) for i in ids], tmp, size, delay_ms,
                 keep=ids.index(keep_id))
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
            return {"photo_id": same["id"], "path": same["rel_path"], "existing": True}
        dest = _publish(tmp, keep_path.parent, f"{started:%Y%m%d_%H%M%S}_연속사진_{len(ids)}장")
        os.utime(dest, (started.timestamp(), started.timestamp()))
        photo_id = pix.index_file_retry(conn, cfg, medium, root, media_id, dest, actor=actor)
        if photo_id is None:
            raise BurstError("만든 GIF 를 사진 목록에 등록하지 못했습니다")

        def finish():
            # 오래된 사진 자동 숨김 지정(hide_until_year/sensitive_until_year)보다 원본 사진들의 현재 상태를 따릅니다
            if not any(rows[i]["sensitive"] for i in ids):
                pix.unmark_sensitive(conn, [sha])
            if not any(rows[i]["hidden"] for i in ids):
                pix.unmark_hidden(conn, [sha])
            # phash 를 비워 GIF 가 '비슷한 사진' 정리에서 원본 대신 지워지거나 남겨지지 않게 합니다
            conn.execute("UPDATE photos SET taken_at = ?, phash = NULL WHERE id = ?", (first["taken_at"], photo_id))
            conn.executemany("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                             [(sha, t["tag"], t["source"]) for t in _common_tags(conn, [rows[i]["sha256"] for i in ids])])
            conn.commit()

        pix.with_db_retry(conn, finish, immediate=True)
        return {"photo_id": photo_id, "path": str(dest.relative_to(root)), "existing": False}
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
