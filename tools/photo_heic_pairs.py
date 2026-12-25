#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📎 HEIC·JPG 짝 찾기 — 아이폰 원본(HEIC)과 거기서 변환된 JPG 를 짝짓습니다. (DB 만 읽고 파일은 건드리지 않음)

짝의 조건 (모두 맞아야 함):
  1. 촬영 시각이 소수점 이하 초(SubsecTimeOriginal)까지 같음 — 연속 촬영한 다른 컷과 구분됩니다
  2. 카메라 기종이 같음
그다음 이미지(pHash, 회전·반전 변형 포함)를 비교해 나눕니다.
  same  : 이미지도 같음 → JPG 를 정리해도 되는 후보
  check : 편집본이거나 JPG 에만 있는 정보가 있어 사람이 확인해야 함 (reasons 에 이유)
촬영 정보가 지워진 사진(메신저로 받은 사진 등)은 짝으로 보지 않습니다.
"""

import json
import re
from collections import defaultdict

import photo_index as pix

SAME_DISTANCE = 6            # pHash 거리가 이 이하이면 같은 이미지로 봅니다
JPG_FORMATS = ("JPEG", "MPO")
_EDITED_NAME = re.compile(r"^IMG_E\d", re.IGNORECASE)   # 아이폰이 편집본에 붙이는 이름
_CARRY_FLAGS = ("liked", "sensitive", "hidden")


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


def _by_sha(conn, sql, shas):
    out = defaultdict(list)
    for chunk in _chunks(shas):
        for r in conn.execute(sql.format(marks=",".join("?" * len(chunk))), chunk):
            out[r[0]].append(r)
    return out


def _jpg_only_info(conn, pairs):
    """옮겨 줄 수 없어 사람이 확인해야 하는, JPG 에만 직접 붙인 정보. {jpg id: [이유]}"""
    shas = {r["sha256"] for pair in pairs for r in pair}
    flags = {s: rows[0] for s, rows in _by_sha(
        conn, "SELECT sha256, note, user_title, crop_json, highlights_json FROM photo_flags WHERE sha256 IN ({marks})",
        shas).items()}
    people = _by_sha(conn, """SELECT sha256, person_id, source FROM photo_faces
                              WHERE person_id IS NOT NULL AND COALESCE(ignored, 0) = 0 AND sha256 IN ({marks})""", shas)
    voices = _by_sha(conn, "SELECT sha256 FROM photo_voice_notes WHERE sha256 IN ({marks})", shas)
    # 연표 표(history_events)는 대시보드가 만들므로 아직 없을 수 있습니다
    has_events = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'history_events'").fetchone()
    events = _by_sha(conn, "SELECT photo_sha256 FROM history_events WHERE photo_sha256 IN ({marks})",
                     shas if has_events else ())
    out = defaultdict(list)
    for heic, jpg in pairs:
        hs, js, why = heic["sha256"], jpg["sha256"], out[jpg["id"]]
        hf, jf = flags.get(hs), flags.get(js)
        if jf:
            for col, label in (("note", "설명"), ("user_title", "제목")):
                if jf[col] and hf and hf[col] and jf[col] != hf[col]:
                    why.append(f"{label}이 HEIC 와 다름")
            if jf["crop_json"] or jf["highlights_json"] not in (None, "", "[]"):
                why.append("JPG 에만 자르기·강조 편집이 있음")
        known = {r["person_id"] for r in people.get(hs, ())}
        if any(r["source"] == "manual" and r["person_id"] not in known for r in people.get(js, ())):
            why.append("JPG 에만 직접 지정한 얼굴 이름이 있음")
        if js in voices:
            why.append("JPG 에 음성 메모가 있음")
        if js in events:
            why.append("JPG 가 연표 사진으로 쓰임")
    return out


def find_pairs(conn, allowed_sql="1"):
    """[{heic, jpgs: [{id, kind, distance, reasons, ...}]}] — 최근에 찍은 것부터. HEIC 하나에 JPG 가 여럿일 수 있습니다.
    allowed_sql: photos 별칭 p 에 거는 조건 (민감·숨김 사진 제외용)."""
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
        distance, reasons = _distance(heic, jpg), []
        if distance > SAME_DISTANCE:
            reasons.append("이미지가 다름 (자르기 등 편집본으로 보임)")
        elif any(_EDITED_NAME.match(p.rsplit("/", 1)[-1]) for p in names[jpg["id"]]):
            reasons.append("아이폰 편집본 이름(IMG_E…)")
        if (jpg["width"] or 0) * (jpg["height"] or 0) > (heic["width"] or 0) * (heic["height"] or 0):
            reasons.append("JPG 해상도가 더 큼")
        reasons += info.get(jpg["id"], [])
        group = groups.setdefault(heic["id"], {"heic": item(heic), "jpgs": []})
        group["jpgs"].append({**item(jpg), "kind": "check" if reasons else "same",
                              "distance": distance, "reasons": reasons})
    for g in groups.values():
        g["jpgs"].sort(key=lambda j: (j["kind"] != "same", j["id"]))
    return sorted(groups.values(), key=lambda g: (g["heic"]["taken_at"], g["heic"]["id"]), reverse=True)


def carry_over(conn, heic, jpg, actor=None):
    """JPG 에 직접 붙인 정보(설명·제목·좋아요·비추천·민감·숨김·태그·링크) 중 HEIC 에 없는 것만 HEIC 로 복사합니다.
    HEIC 에 이미 있는 값은 바꾸지 않습니다. 커밋은 부르는 쪽에서 합니다. 복사한 항목 이름 목록을 돌려줍니다."""
    hs, js, copied = heic["sha256"], jpg["sha256"], []
    jf = conn.execute("SELECT * FROM photo_flags WHERE sha256 = ?", (js,)).fetchone()
    if jf:
        hf = conn.execute("SELECT * FROM photo_flags WHERE sha256 = ?", (hs,)).fetchone()
        new = {c: jf[c] for c in ("note", "user_title", *_CARRY_FLAGS) if jf[c] and not (hf and hf[c])}
        if hf and hf["disliked"]:
            new.pop("liked", None)   # 좋아요와 비추천은 함께 쓰지 않습니다
        if jf["disliked"] and not (hf and (hf["liked"] or hf["disliked"])) and "liked" not in new:
            new["disliked"] = 1
        if new:
            conn.execute("INSERT OR IGNORE INTO photo_flags (sha256) VALUES (?)", (hs,))
            conn.execute(f"UPDATE photo_flags SET {', '.join(c + ' = ?' for c in new)}, updated_at = ? WHERE sha256 = ?",
                         [*new.values(), pix.now_iso(), hs])
            labels = {"note": "설명", "user_title": "제목", "liked": "좋아요", "disliked": "비추천",
                      "sensitive": "민감", "hidden": "숨김"}
            copied += [labels[c] for c in new]
    tags = [r[0] for r in conn.execute(
        """SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'user'
           AND tag NOT IN (SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'user')""", (js, hs))]
    conn.executemany("""INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')
                        ON CONFLICT(sha256, tag) DO UPDATE SET source = 'user'""", [(hs, t) for t in tags])
    copied += [f"#{t}" for t in tags]
    links = conn.execute("""SELECT url, title, created_at FROM photo_links WHERE sha256 = ?
                            AND url NOT IN (SELECT url FROM photo_links WHERE sha256 = ?)""", (js, hs)).fetchall()
    conn.executemany("INSERT INTO photo_links (sha256, url, title, created_at) VALUES (?, ?, ?, ?)",
                     [(hs, *tuple(r)) for r in links])
    copied += ["링크"] * bool(links)
    if copied:
        pix.record_photo_history(conn, heic["id"], "tag_updated", actor=actor or "HEIC·JPG 짝 정리", sha256=hs,
                                 detail=f"정리한 JPG 에서 가져옴: {', '.join(copied)}")
    return copied
