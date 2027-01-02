#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📎 HEIC·JPG 짝 찾기 — 아이폰 원본(HEIC)과 거기서 변환된 JPG 를 짝짓습니다. (파일은 읽기만 함)

짝의 조건 (모두 맞아야 함):
  1. 촬영 시각이 소수점 이하 초(SubsecTimeOriginal)까지 같음 — 연속 촬영한 다른 컷과 구분됩니다
  2. 카메라 기종이 같음
그다음 이미지(pHash, 회전·반전 변형 포함)와 실제 그림(compare_images)을 비교해 나눕니다.
  same  : 이미지도 같음 → JPG 를 정리해도 되는 후보
  check : 편집본이거나 JPG 에만 있는 정보가 있어 사람이 확인해야 함 (reasons 에 이유)
pHash 는 색 보정이나 작은 글자를 구분하지 못하므로, 실제 그림을 비교하기 전에는 same 으로 보지 않습니다.
비교는 원본을 읽어 느리므로 check_pairs 가 따로 하고, 결과는 photo_pair_checks 에 남깁니다 (photo_diff 도 함께 씁니다).
촬영 정보가 지워진 사진(메신저로 받은 사진 등)은 짝으로 보지 않습니다.
"""

import json
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import photo_index as pix
import disk_detach  # 💾 디스크 안전 분리 — drain 중에는 그림 비교를 멈춤

SAME_DISTANCE = 6            # pHash 거리가 이 이하이면 같은 이미지로 봅니다
JPG_FORMATS = ("JPEG", "MPO")
_EDITED_NAME = re.compile(r"^IMG_E\d", re.IGNORECASE)   # 아이폰이 편집본에 붙이는 이름
_CARRY_FLAGS = ("liked", "sensitive")      # hidden 은 사람의 수동 해제를 지키는 규칙(merged_hidden)으로 따로 다룹니다
CHECK_VERSION = 1            # compare_images 의 방법을 바꾸면 올립니다
# 실제 사진 192쌍에서 변환만 한 JPG 는 평균 0.4 미만·칸 1 이하, 편집본은 평균 1.9 이상·칸 7 이상이었습니다
MAX_DIFF = 1.0               # 그림 전체의 평균 차이 (색 보정)
MAX_LOCAL_DIFF = 4.0         # 가장 많이 다른 칸의 차이 (글자·스티커)
RESIZED_MAX_DIFF = 3.0       # 크기가 다른 사본끼리의 기준 (photo_diff 와 같은 값)
RESIZED_MAX_LOCAL_DIFF = 10.0
CHECK_RETRY = timedelta(minutes=10)   # 원본을 읽지 못한 짝을 다시 비교하기까지
# 📎 썸네일 우선 비교 — 이미 만들어 둔 대시보드 작은 썸네일(size=s, 320px)로 먼저 비교합니다.
# 100px 로 줄인 값을 1차로 보고, '같음' 후보만 원래 썸네일 크기(320px)에서 국소 차이를 한 번 더 확인합니다.
# 두 값 모두 확실할 때만 결과를 저장하고, 경계값이면 원본 12MP 를 읽는 기존 비교로 넘깁니다 (오탐 방지).
THUMB_COMPARE_SIZE = "s"
THUMB_COARSE = 100           # 1차 비교 크기 (작은 JPEG 재압축 잡음을 덜어 냄)
THUMB_GUARD = 320            # 국소 차이 확인 크기 (원래 s 썸네일 크기)
THUMB_SAME_DIFF = 0.75       # 이 안이면 '확실히 같음' 후보 (원본 기준 1.0 보다 보수적)
THUMB_SAME_LOCAL = 3.0       # (원본 기준 4.0 보다 보수적)
THUMB_GUARD_LOCAL = 4.0      # 320px 썸네일에서 이보다 큰 국소 차이가 보이면 원본으로 다시 확인
THUMB_DIFF_MARGIN = 2.0      # 기준보다 이만큼 크면 '확실히 다름' (원본으로 확인하지 않음)
THUMB_LOCAL_MARGIN = 6.0     # 썸네일 재생성 시점 차이로 생기는 색·압축 오차까지 여유를 둠
# 촬영 월 폴더(202506, 2506)와 연도 폴더(2025, 25년도). 그 밖의 폴더는 사람이 이름 붙여 모은 것으로 봅니다
_DATE_FOLDER = re.compile(r"^(\d{4}|\d{6}|\d{2,4}년도?)$")


def _chunks(items, size=400):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _subsec(exif_json):
    """EXIF 의 촬영 시각 소수점 이하 초. 없거나 읽을 수 없으면 None."""
    try:
        data = json.loads(exif_json or "{}")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    for key, value in data.items():
        if key.lower() == "subsectimeoriginal":
            return str(value).strip("\0 ") or None
    return None


def _distance(a, b):
    """두 사진의 pHash 거리 (어느 쪽이든 회전·반전한 변형 포함 최솟값)."""
    def hashes(r):
        return [int(h, 16) for h in [r["phash"]] + (r["phash_variants"] or "").split(",") if h]
    base_a, base_b = int(a["phash"], 16), int(b["phash"], 16)
    return min([(h ^ base_b).bit_count() for h in hashes(a)] + [(h ^ base_a).bit_count() for h in hashes(b)])


def _load_compare_image(path):
    """원본을 비교용 크기(긴 변 1000)로 읽습니다 (EXIF 방향 반영)."""
    from PIL import ImageOps
    import pillow_heif
    pillow_heif.register_heif_opener()
    with pix.open_image_for_read(path) as img:
        img.draft("RGB", (1600, 1600))   # JPEG 은 축소 디코딩 (HEIC 은 내장 썸네일이 없으면 원본 디코딩)
        out = ImageOps.exif_transpose(img).convert("RGB")
    out.thumbnail((1000, 1000))
    return out


def _diff_images(heic, jpg, size=400, grid=25):
    """이미 메모리에 읽은 두 그림의 차이 (turn, diff, local_diff). 비율이 다르면 (None, None, None)."""
    from PIL import Image, ImageChops, ImageStat
    base = heic.resize((size, size))
    best = (None, None, None)
    for turn in (0, 90, 180, 270):
        turned = jpg.rotate(turn, expand=True)
        gap = abs(turned.width / turned.height - heic.width / heic.height)
        # 썸네일 정수 크기 반올림(±1px)까지 같은 비율로 봅니다 — 아주 긴 파노라마는 반올림 때문에
        # 비율 차이가 0.01 을 넘어 엉뚱하게 '가로세로 비율이 다름' 이 되지 않도록
        rounding_ok = abs(turned.width * heic.height - heic.width * turned.height) <= max(turned.width, turned.height, heic.width, heic.height) * 1.5
        if gap > 0.01 and not rounding_ok:
            continue
        delta = ImageChops.difference(base, turned.resize((size, size))).convert("L")
        diff = ImageStat.Stat(delta).mean[0]
        if best[1] is None or diff < best[1]:
            best = (turn, round(diff, 3), float(delta.resize((grid, grid), Image.BOX).getextrema()[1]))
    return best


def compare_images(heic_path, jpg_path):
    """두 원본의 그림 차이 (turn, diff, local_diff). 가로세로 비율이 다르면(자르기) (None, None, None)."""
    return _diff_images(_load_compare_image(heic_path), _load_compare_image(jpg_path))


def _thumb_for_compare(conn, photo):
    """이 사진의 비교용 썸네일 경로. 보기 회전·크롭·강조가 있거나 썸네일이 없거나 비율이 맞지 않으면 None."""
    sha, width, height = photo.get("sha256"), photo.get("width"), photo.get("height")
    if not sha or not width or not height:
        return None
    row = conn.execute("SELECT rotation, crop_json, highlights_json FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
    if row:
        if (row["rotation"] or 0) % 360:
            return None
        if pix.parse_crop(row["crop_json"]) is not None or pix.parse_highlights(row["highlights_json"]):
            return None
    path = pix.thumb_path(sha, THUMB_COMPARE_SIZE)
    try:
        if not path.is_file():
            return None
        from PIL import Image
        with Image.open(path) as img:
            tw, th = img.size
    except Exception:
        return None
    if min(tw, th) < THUMB_COARSE:
        return None
    # 원본의 가로세로 비율(방향 무관하게 긴 변/짧은 변)과 썸네일 비율이 맞아야 합니다
    orig = sorted((width, height))
    thumb = sorted((tw, th))
    if th <= 0 or orig[0] <= 0:
        return None
    if abs(orig[0] / orig[1] - thumb[0] / thumb[1]) > 0.02:
        return None
    return path


def _compare_limits(heic, jpg):
    """두 사진에 적용되는 판정 기준 (같은 크기: HEIC·JPG 짝 기준, 크기가 다르면: 줄인 사본 기준)."""
    hw, hh, jw, jh = heic.get("width") or 0, heic.get("height") or 0, jpg.get("width") or 0, jpg.get("height") or 0
    if not (hw and hh and jw and jh):
        return None
    if sorted((hw, hh)) == sorted((jw, jh)):
        return MAX_DIFF, MAX_LOCAL_DIFF
    return RESIZED_MAX_DIFF, RESIZED_MAX_LOCAL_DIFF


def compare_images_thumbs(conn, heic, jpg):
    """썸네일로 먼저 비교합니다. 확실히 같거나 확실히 다를 때만 (turn, diff, local_diff) 를 돌려주고,
    썸네일이 없거나 규약(회전·크롭·비율)이 다르거나 경계값이면 None → 부르는 쪽이 원본 비교로 폴백합니다."""
    limits = _compare_limits(heic, jpg)
    if limits is None:
        return None
    hpath, jpath = _thumb_for_compare(conn, heic), _thumb_for_compare(conn, jpg)
    if hpath is None or jpath is None:
        return None
    try:
        from PIL import Image
        with Image.open(hpath) as img:
            h_img = img.convert("RGB")
        with Image.open(jpath) as img:
            j_img = img.convert("RGB")
        coarse = _diff_images(h_img, j_img, THUMB_COARSE)
        if coarse[1] is None:
            return None   # 비율이 다르면 원본으로 확인
        turn, diff, local = coarse
        if diff <= THUMB_SAME_DIFF and local <= THUMB_SAME_LOCAL:
            guard = _diff_images(h_img, j_img, THUMB_GUARD)
            if guard[1] is not None and guard[0] == turn and guard[2] <= THUMB_GUARD_LOCAL:
                return (turn, diff, local)
            return None   # 320px 에서 국소 차이가 보이면 원본으로 다시 확인
        limit_diff, limit_local = limits
        if diff >= limit_diff + THUMB_DIFF_MARGIN or local >= limit_local + THUMB_LOCAL_MARGIN:
            return (turn, diff, local)   # 확실히 다름
        return None
    except Exception:
        return None


def compare_pair(conn, heic, jpg, heic_path, jpg_path):
    """썸네일 우선 비교 → 애매하면 원본 비교."""
    fast = compare_images_thumbs(conn, heic, jpg)
    if fast is not None:
        return fast
    return compare_images(heic_path, jpg_path)


def check_pairs(conn, pairs, source_path, budget=3.0):
    """아직 비교하지 않은 짝의 그림을 비교해 저장합니다. budget 초가 지나면 멈춥니다 (한 짝은 꼭 비교). 비교한 수를 돌려줍니다.
    pairs: [(heic, jpg)], source_path(photo_id): 연결된 매체의 원본 경로 또는 None."""
    started, done = time.monotonic(), 0
    for heic, jpg in pairs:
        if done and (time.monotonic() - started > budget or disk_detach.active()):
            break
        result, error = (None, None, None), None
        try:
            paths = source_path(heic["id"]), source_path(jpg["id"])
            if None in paths:
                error = "원본이 연결되어 있지 않음"
            else:
                result = compare_pair(conn, heic, jpg, *paths)
        except Exception as exc:   # 손상된 사진 하나 때문에 목록 전체가 막히지 않게 합니다
            error = f"{type(exc).__name__}: {exc}"[:200]
        row = (heic["sha256"], jpg["sha256"], CHECK_VERSION, *result, error, pix.now_iso())
        pix.with_db_retry(conn, lambda: conn.execute(
            """INSERT OR REPLACE INTO photo_pair_checks
               (heic_sha256, jpg_sha256, version, turn, diff, local_diff, error, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            row), immediate=True, commit=True)
        done += 1
    return done


def _picture_reason(row):
    """그림 비교 결과 → (확인이 필요한 이유 또는 None, 아직 비교해야 하는지)."""
    if row is None or row["version"] != CHECK_VERSION:
        return "아직 그림을 비교하지 않음", True
    if row["error"]:
        try:
            stale = datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"]) > CHECK_RETRY
        except (TypeError, ValueError):
            stale = True
        return "원본을 읽지 못해 그림을 비교하지 못함", stale
    if row["diff"] is None:
        return "가로세로 비율이 다름 (자르기 등 편집본으로 보임)", False
    if row["diff"] > MAX_DIFF or row["local_diff"] > MAX_LOCAL_DIFF:
        return "색이나 글자 등 그림이 다름 (편집본으로 보임)", False
    # 그림 방향이 달라도(turn) 3원칙의 회전 병합으로 남길 사진의 보기 회전을 맞춰 줍니다
    return None, False


def _event_folders(heic_paths, jpg_paths):
    """JPG 를 정리하면 이 사진이 빠지게 되는, 사람이 이름 붙인 폴더들."""
    have = {p.rpartition("/")[0] for p in heic_paths}
    folders = {p.rpartition("/")[0] for p in jpg_paths} - have
    return sorted(name for name in (f.rpartition("/")[2] for f in folders) if name and not _DATE_FOLDER.match(name))


def _by_sha(conn, sql, shas):
    out = defaultdict(list)
    for chunk in _chunks(shas):
        for r in conn.execute(sql.format(marks=",".join("?" * len(chunk))), chunk):
            out[r[0]].append(r)
    return out


def _jpg_only_info(conn, pairs):
    """옮겨 줄 수 없어 사람이 확인해야 하는, JPG 에만 직접 붙인 정보. {jpg id: [이유]}
    설명·제목·태그·좋아요·회전·얼굴 이름은 3원칙의 병합(carry_over)으로 HEIC 에 옮겨지므로 막지 않습니다."""
    shas = {r["sha256"] for pair in pairs for r in pair}
    flags = {s: rows[0] for s, rows in _by_sha(
        conn, "SELECT sha256, crop_json, highlights_json FROM photo_flags WHERE sha256 IN ({marks})",
        shas).items()}
    voices = _by_sha(conn, "SELECT sha256 FROM photo_voice_notes WHERE sha256 IN ({marks})", shas)
    # 연표 표(history_events)는 대시보드가 만들므로 아직 없을 수 있습니다
    has_events = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'history_events'").fetchone()
    events = _by_sha(conn, "SELECT photo_sha256 FROM history_events WHERE photo_sha256 IN ({marks})",
                     shas if has_events else ())
    out = defaultdict(list)
    for heic, jpg in pairs:
        js, why = jpg["sha256"], out[jpg["id"]]
        jf = flags.get(js)
        if jf and (jf["crop_json"] or jf["highlights_json"] not in (None, "", "[]")):
            why.append("JPG 에만 자르기·강조 편집이 있음")
        if js in voices:
            why.append("JPG 에 음성 메모가 있음")
        if js in events:
            why.append("JPG 가 연표 사진으로 쓰임")
    return out


def find_pairs(conn, allowed_sql="1"):
    """[{heic, jpgs: [{id, kind, distance, reasons, unchecked, ...}]}] — 최근에 찍은 것부터. HEIC 하나에 JPG 가 여럿일 수 있습니다.
    allowed_sql: photos 별칭 p 에 거는 조건 (민감·숨김 사진 제외용).
    unchecked: 아직 그림을 비교하지 않아 check_pairs 가 필요한 JPG (그동안은 check 로 둡니다)."""
    moments = defaultdict(list)
    for r in conn.execute(
            f"""SELECT p.id, p.sha256, p.format, p.taken_at, p.camera_model FROM photos p
                WHERE p.format IN ('HEIF', 'JPEG', 'MPO') AND p.phash IS NOT NULL AND p.taken_at IS NOT NULL
                  AND p.camera_model IS NOT NULL AND ({allowed_sql})
                  AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)"""):
        moments[(r["taken_at"][:19], r["camera_model"])].append(r)
    # EXIF 전체를 읽는 것은 무거우므로 같은 초에 HEIC 와 JPG 가 함께 있는 사진만 읽습니다
    ids = [r["id"] for rows in moments.values()
           if {"HEIF"} < {("HEIF" if r["format"] == "HEIF" else "JPG") for r in rows} for r in rows]
    exact = defaultdict(lambda: ([], []))
    for chunk in _chunks(ids):
        for r in conn.execute(
                f"""SELECT id, sha256, format, taken_at, camera_model, width, height, size_bytes, phash, phash_variants, exif_json
                    FROM photos WHERE id IN ({','.join('?' * len(chunk))})""", chunk):
            sub = _subsec(r["exif_json"])
            if sub is not None:
                exact[(r["taken_at"][:19], sub, r["camera_model"])][r["format"] != "HEIF"].append(r)
    pairs = []
    for heics, jpgs in exact.values():
        for jpg in jpgs if heics else ():
            pairs.append((min(heics, key=lambda h: (_distance(h, jpg), h["id"])), jpg))
    info = _jpg_only_info(conn, pairs)
    checks = {(r["heic_sha256"], r["jpg_sha256"]): r for r in conn.execute("SELECT * FROM photo_pair_checks")} if pairs else {}
    names = defaultdict(list)
    for chunk in _chunks({r["id"] for pair in pairs for r in pair}):
        for f in conn.execute(f"""SELECT photo_id, rel_path FROM photo_files WHERE missing = 0
                                  AND photo_id IN ({','.join('?' * len(chunk))}) ORDER BY id""", chunk):
            names[f["photo_id"]].append(f["rel_path"])

    def item(r):
        return {"id": r["id"], "sha256": r["sha256"], "width": r["width"], "height": r["height"],
                "size_bytes": r["size_bytes"], "taken_at": r["taken_at"], "paths": names[r["id"]]}

    groups = {}
    for heic, jpg in pairs:
        distance, reasons, unchecked = _distance(heic, jpg), [], False
        if distance > SAME_DISTANCE:
            reasons.append("이미지가 다름 (자르기 등 편집본으로 보임)")
        else:
            why, unchecked = _picture_reason(checks.get((heic["sha256"], jpg["sha256"])))
            if why:
                reasons.append(why)
            if any(_EDITED_NAME.match(p.rsplit("/", 1)[-1]) for p in names[jpg["id"]]):
                reasons.append("아이폰 편집본 이름(IMG_E…)")
        # 이름 붙은 폴더에 JPG 만 있는 경우는 3원칙의 위치 선택으로 HEIC 원본을 그 폴더로 옮겨 남깁니다
        # (cleanup/heic-pairs 가 trash 뒤 relocate). '자동 올리기' 폴더는 이름 붙은 폴더로 보지 않습니다.
        if (jpg["width"] or 0) * (jpg["height"] or 0) > (heic["width"] or 0) * (heic["height"] or 0):
            reasons.append("JPG 해상도가 더 큼")
        reasons += info.get(jpg["id"], [])
        group = groups.setdefault(heic["id"], {"heic": item(heic), "jpgs": []})
        group["jpgs"].append({**item(jpg), "kind": "check" if reasons else "same",
                              "distance": distance, "reasons": reasons, "unchecked": unchecked})
    for g in groups.values():
        g["jpgs"].sort(key=lambda j: (j["kind"] != "same", j["id"]))
    return sorted(groups.values(), key=lambda g: (g["heic"]["taken_at"], g["heic"]["id"]), reverse=True)


def check_pair_keys(conn, allowed_sql="1"):
    """HEIC·JPG 짝 화면에서 '확인 필요(check)' 로 보는 짝 (frozenset((heic_id, jpg_id)) 집합).
    비슷한 사진 정리의 '그림이 같은 사본' 판정이 이 짝들을 '그림 같음' 으로 반대로 추천하지 않게 할 때 씁니다."""
    return {frozenset((g["heic"]["id"], j["id"])) for g in find_pairs(conn, allowed_sql)
            for j in g["jpgs"] if j["kind"] == "check"}


def _merge_text(keep_text, drop_text, sep="\n"):
    """설명·제목 병합 — 한쪽이 비면 다른 쪽, 둘 다 있고 다르면 둘 다 남깁니다 (같은 말이 이미 있으면 한 번만)."""
    k, d = (keep_text or "").strip(), (drop_text or "").strip()
    if not d or d in k:
        return k or None
    if not k or k in d:
        return d
    return f"{k}{sep}{d}"


def _pair_turn(conn, keep_sha, drop_sha):
    """(turn, keep_is_first) — photo_pair_checks 기준. 비교 결과가 없으면 방향 정보가 같을 때만 0."""
    rows = {r["sha256"]: r for r in conn.execute(
        "SELECT sha256, format, width, height, orientation FROM photos WHERE sha256 IN (?, ?)", (keep_sha, drop_sha))}
    kp, dp = rows.get(keep_sha), rows.get(drop_sha)
    if kp is None or dp is None:
        return None, False
    first, second = sorted((keep_sha, drop_sha), key=lambda s: (rows[s]["format"] != "HEIF", s))
    keep_is_first = first == keep_sha
    row = conn.execute("SELECT turn, diff, error, version FROM photo_pair_checks WHERE heic_sha256 = ? AND jpg_sha256 = ?",
                       (first, second)).fetchone()
    if row is not None and not row["error"] and row["diff"] is not None and row["version"] == CHECK_VERSION:
        return int(row["turn"] or 0) % 360, keep_is_first
    same_shape = sorted((kp["width"] or 0, kp["height"] or 0)) == sorted((dp["width"] or 0, dp["height"] or 0))
    if same_shape and (kp["orientation"] or 1) == (dp["orientation"] or 1):
        return 0, keep_is_first
    return None, keep_is_first


def carry_over(conn, heic, jpg, actor=None):
    """버려지는 사진(jpg)의 정보를 남길 사진(heic)으로 병합합니다 (3원칙: 회전·설명·태그는 병합).
    설명·제목(다르면 둘 다), 좋아요/비추천, 민감(OR), 숨김(사람이 직접 숨김 해제한 사진은 덮지 않는 규칙 —
    pix.merged_hidden), 보기 회전(방향차 반영), 직접 쓴/AI 태그, 링크, 비어 있는 촬영 시각·GPS 를 옮깁니다. 커밋은 부르는 쪽에서 합니다. 옮긴 항목 이름 목록을 돌려줍니다."""
    hs, js, copied = heic["sha256"], jpg["sha256"], []
    jf = conn.execute("SELECT * FROM photo_flags WHERE sha256 = ?", (js,)).fetchone()
    hf = conn.execute("SELECT * FROM photo_flags WHERE sha256 = ?", (hs,)).fetchone()
    def cur(col, default=0):
        return hf[col] if hf is not None and hf[col] is not None else default

    new = {}
    if jf:
        note = _merge_text(cur("note", ""), jf["note"], "\n")
        if note != (cur("note", "") or None):
            new["note"] = note
        title = _merge_text(cur("user_title", ""), jf["user_title"], " / ")
        if title != (cur("user_title", "") or None):
            new["user_title"] = title
        liked = 1 if (cur("liked") or jf["liked"]) else 0
        if liked != (cur("liked") or 0):
            new["liked"] = liked
        disliked = 1 if ((cur("disliked") or jf["disliked"]) and not liked) else 0
        if disliked != (cur("disliked") or 0):
            new["disliked"] = disliked
        for col in _CARRY_FLAGS[1:]:       # sensitive — 하나라도 지정돼 있으면 남깁니다 (안전한 쪽으로)
            if (jf[col] or 0) and not (cur(col) or 0):
                new[col] = 1
    # 숨김 — 버려지는 사본이 숨김 사진이면 남길 사진도 숨기지만, 사람이 직접 숨김 해제한 사진은 덮지 않습니다
    keep_hidden = cur("hidden") or 0
    hidden, hidden_action = pix.merged_hidden(conn, hs, keep_hidden, js, (jf["hidden"] if jf else 0) or 0)
    if hidden != keep_hidden:
        new["hidden"] = hidden
    # 보기 회전 — 버려지는 사진의 화면 방향에 맞도록 남길 사진의 회전을 정합니다 (그림 방향차 turn 반영)
    from photo_diff import merged_rotation
    turn, keep_is_first = _pair_turn(conn, hs, js)
    rot, _why = merged_rotation(cur("rotation", 0), (jf["rotation"] if jf else 0) or 0, turn, keep_is_first)
    if rot is not None and rot != (cur("rotation") or 0):
        new["rotation"] = rot
    if new:
        conn.execute("INSERT OR IGNORE INTO photo_flags (sha256) VALUES (?)", (hs,))
        conn.execute(f"UPDATE photo_flags SET {', '.join(c + ' = ?' for c in new)}, updated_at = ? WHERE sha256 = ?",
                     [*new.values(), pix.now_iso(), hs])
        labels = {"note": "설명", "user_title": "제목", "liked": "좋아요", "disliked": "비추천",
                  "sensitive": "민감", "hidden": "숨김" if new.get("hidden") else "숨김 해제", "rotation": "회전"}
        if hidden_action == "unhide":
            pix.record_carried_unhide(conn, hs, hidden_action)
        copied += [labels[c] for c in new]
    # 태그 — 직접 쓴 태그(user)와 AI 태그 모두, 남길 사진에 없는 것만 (같은 태그는 user 가 이김)
    drop_tags = {r["tag"]: r["source"] for r in conn.execute("SELECT tag, source FROM photo_tags WHERE sha256 = ?", (js,))}
    keep_tags = {r["tag"]: r["source"] for r in conn.execute("SELECT tag, source FROM photo_tags WHERE sha256 = ?", (hs,))}
    added = []
    for t, src in drop_tags.items():
        if t not in keep_tags:
            conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)", (hs, t, src))
            added.append(t)
        elif src == "user" and keep_tags[t] != "user":
            conn.execute("UPDATE photo_tags SET source = 'user' WHERE sha256 = ? AND tag = ?", (hs, t))
    copied += [f"#{t}" for t in sorted(added)]
    links = conn.execute("""SELECT url, title, created_at FROM photo_links WHERE sha256 = ?
                            AND url NOT IN (SELECT url FROM photo_links WHERE sha256 = ?)""", (js, hs)).fetchall()
    conn.executemany("INSERT INTO photo_links (sha256, url, title, created_at) VALUES (?, ?, ?, ?)",
                     [(hs, *tuple(r)) for r in links])
    copied += ["링크"] * bool(links)
    # 남길 사진에 비어 있는 촬영 시각·GPS 는 버려지는 사진의 값으로 채웁니다
    kp = conn.execute("SELECT taken_at, gps_latitude, gps_longitude, gps_altitude, gps_timestamp FROM photos WHERE sha256 = ?", (hs,)).fetchone()
    dp = conn.execute("SELECT taken_at, gps_latitude, gps_longitude, gps_altitude, gps_timestamp FROM photos WHERE sha256 = ?", (js,)).fetchone()
    fill = {}
    if kp is not None and dp is not None:
        if not kp["taken_at"] and dp["taken_at"]:
            fill["taken_at"] = dp["taken_at"]
        if kp["gps_latitude"] is None and dp["gps_latitude"] is not None:
            for col in ("gps_latitude", "gps_longitude", "gps_altitude", "gps_timestamp"):
                fill[col] = dp[col]
    if fill:
        conn.execute(f"UPDATE photos SET {', '.join(c + ' = ?' for c in fill)} WHERE sha256 = ?", [*fill.values(), hs])
        if "taken_at" in fill:
            copied.append("촬영 시각")
        if "gps_latitude" in fill:
            copied.append("위치 정보")
    if copied:
        pix.record_photo_history(conn, heic["id"], "tag_updated", actor=actor or "HEIC·JPG 짝 정리", sha256=hs,
                                 detail=f"정리한 중복 사본에서 가져옴: {', '.join(copied)}")
    return copied
