#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔍 비슷한 사진끼리 무엇이 다른지 — 비슷한 사진 정리 화면에서 사진마다 보여 줄 설명을 만듭니다. (파일은 읽기만 함)

연속으로 찍은 사진은 첫 장과의 촬영 간격을, 그 밖의 사진은 기준 사진(추천 대표)과 그림·크기·촬영 정보를 비교합니다.
그림 비교(photo_heic_pairs.compare_images)는 원본을 읽어 느리므로 결과를 photo_pair_checks 에 남기고,
아직 비교하지 않은 사진은 pending 으로 알려 줍니다. 화면이 check_pairs 를 나눠 부른 뒤 다시 설명을 받습니다.
"""

import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import photo_burst
import photo_heic_pairs as heic_pairs
import photo_index as pix

SAME_ACTION = "same_copy_found"   # 스캔이 새로 찾은 사본의 자동 처리 기록 (photo_auto_log)
NOTICE_DAYS = 30                  # 이 기간에 찾은 사본만 알립니다
COPY_DISTANCE = 2            # 사본으로 볼 pHash 거리
SMALLER = 0.95               # 화소 수가 이 비율보다 적으면 줄인 사본
# 크기를 줄인 사본은 다시 압축하며 조금 달라집니다 (실제 사진 표본에서 대부분 평균 3·칸 10 이하)
RESIZED_DIFF, RESIZED_LOCAL_DIFF = heic_pairs.RESIZED_MAX_DIFF, heic_pairs.RESIZED_MAX_LOCAL_DIFF
SAME_BYTES = 0.001           # 찍은 시각이 다른 사진은 파일 크기까지 거의 같을 때만 같은 그림인지 비교합니다


def _pixels(p):
    return (p["width"] or 0) * (p["height"] or 0)


def _shape(p):
    return tuple(sorted((p["width"] or 0, p["height"] or 0)))


def _time(p):
    """촬영 시각. 날짜만 있거나 없으면 None."""
    try:
        return datetime.fromisoformat(p["taken_at"][:19]) if len(p["taken_at"] or "") >= 19 else None
    except ValueError:
        return None


def load(conn, ids):
    """설명에 필요한 사진 정보 {id: {...}}. mine: 직접 붙인 설명·제목·태그가 있는지, folders: 들어 있는 폴더들."""
    out, folders = {}, defaultdict(set)
    for chunk in heic_pairs._chunks(set(ids)):
        marks = ",".join("?" * len(chunk))
        for f in conn.execute(f"SELECT photo_id, rel_path FROM photo_files WHERE missing = 0 AND photo_id IN ({marks})", chunk):
            folders[f["photo_id"]].add(f["rel_path"].rpartition("/")[0])
        for r in conn.execute(
                f"""SELECT id, sha256, format, COALESCE(media_type, 'image') AS media_type, taken_at, width, height, size_bytes,
                           sharpness, clipped_ratio, phash, phash_variants, gps_latitude, exif_json,
                           EXISTS (SELECT 1 FROM photo_flags f WHERE f.sha256 = p.sha256
                                   AND (COALESCE(f.note, '') <> '' OR COALESCE(f.user_title, '') <> ''))
                           OR EXISTS (SELECT 1 FROM photo_tags t WHERE t.sha256 = p.sha256 AND t.source = 'user') AS mine
                    FROM photos p WHERE id IN ({marks})""", chunk):
            out[r["id"]] = {**dict(r), "time": _time(r), "subsec": photo_burst._subsec(r["exif_json"])}
    for pid, p in out.items():
        p["folders"] = folders[pid]
    return out


def pair_order(a, b):
    """photo_pair_checks 에 저장하는 순서 (HEIC 먼저, 형식이 같으면 sha256 순서)."""
    return tuple(sorted((a, b), key=lambda p: (p["format"] != "HEIF", p["sha256"])))


def load_checks(conn):
    return {(r["heic_sha256"], r["jpg_sha256"]): r for r in conn.execute("SELECT * FROM photo_pair_checks")}


def compare(checks, a, b):
    """(그림이 어떤지, 돌려서 저장했는지, 아직 비교해야 하는지).
    same: 그림도 크기도 같음 · resized: 크기만 다름 · shape: 가로세로 비율이 다름 · other: 그림이 다름 · None: 모름"""
    first, second = pair_order(a, b)
    row = checks.get((first["sha256"], second["sha256"]))
    if row is None or row["version"] != heic_pairs.CHECK_VERSION or row["error"]:
        return None, False, heic_pairs._picture_reason(row)[1]
    if row["diff"] is None:
        return "shape", False, False
    same_size = _shape(a) == _shape(b)
    limit = (heic_pairs.MAX_DIFF, heic_pairs.MAX_LOCAL_DIFF) if same_size else (RESIZED_DIFF, RESIZED_LOCAL_DIFF)
    if row["diff"] > limit[0] or row["local_diff"] > limit[1]:
        return "other", False, False
    return ("same" if same_size else "resized"), bool(row["turn"]), False


def _gap(a, b):
    """b 가 a 보다 몇 초 뒤인지 (둘 다 있으면 1초 미만까지)."""
    sec = (b["time"] - a["time"]).total_seconds()
    fine = a["subsec"] is not None and b["subsec"] is not None
    return (sec + b["subsec"] - a["subsec"] if fine else sec), fine


def _gap_text(a, b):
    if not a["time"] or not b["time"]:
        return "촬영 시각 모름" if (a["time"] or b["time"]) else "둘 다 촬영 시각 없음"
    sec, fine = _gap(a, b)
    size, when = abs(sec), "뒤" if sec > 0 else "앞"
    if size < 0.005:
        return "같은 시각" if fine else "같은 초에 찍음"
    if size < 60:
        return f"{size:.1f}초 {when}" if fine else f"{size:.0f}초 {when}"
    if size < 3600:
        return f"{size / 60:.0f}분 {when}"
    if a["time"].date() == b["time"].date():
        return f"{size / 3600:.0f}시간 {when}"
    return "다른 날 찍음"


def _facts(ref, p):
    """그림이 같은 사본끼리 다른 점."""
    out = []
    for key, label in (("taken_at", "촬영 시각"), ("gps_latitude", "위치 정보")):
        if (p[key] is None) != (ref[key] is None):
            out.append(f"{label} {'없음' if p[key] is None else '있음'}")
    if ref["time"] and p["time"] and ref["time"] != p["time"]:
        out.append(f"촬영 시각이 다름 ({_gap_text(ref, p)})")
    return out


def _named_folders(ref, p):
    names = {f.rpartition("/")[2] for f in p["folders"] - ref["folders"]}
    return [f"📁 {n}" for n in sorted(names) if n and not heic_pairs._DATE_FOLDER.match(n)]


def _format_label(p):
    """화면에 보여 줄 형식 이름."""
    fmt = (p.get("format") or "").upper()
    if fmt == "HEIF":
        return "HEIC"
    if fmt in ("JPEG", "MPO"):
        return "JPG"
    return fmt or "?"


def _size_text(p):
    n = p.get("size_bytes") or 0
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}MB"   # HEIC·JPG 짝 화면의 용량 표기와 같은 단위(100만 바이트)
    if n >= 1_000:
        return f"{n / 1_000:.0f}KB"
    return f"{n}B"


def photo_spec_text(p):
    """모든 사진에 같은 순서로 보여 주는 스펙 한 줄: 형식 · 해상도 · 용량."""
    return f"{_format_label(p)} · {p.get('width') or '?'}×{p.get('height') or '?'} · {_size_text(p)}"


def note(checks, ref, p):
    """기준 사진 ref 와 비교한 p 의 설명 {"kind", "text", "ref", "pending"}.
    kind: base(대표) · same · resized · other
    모든 사진이 '<판정> · 형식 · 해상도 · 용량' 순서로 시작해 좌우를 나란히 비교할 수 있습니다."""
    spec = photo_spec_text(p)
    if ref["id"] == p["id"]:
        return {"kind": "base", "text": f"📌 대표 · {spec}", "ref": ref["id"], "pending": False}
    if "image" != p["media_type"] or "image" != ref["media_type"]:
        picture, turned, pending = "other", False, False
    else:
        picture, turned, pending = compare(checks, ref, p)
    if picture in ("same", "resized"):
        ratio = _pixels(p) / (_pixels(ref) or 1)
        facts = (["↻ 방향이 다르게 저장됨"] if turned else []) + _facts(ref, p) + _named_folders(ref, p)
        if picture == "same":
            head = "🟰 그림 같음"
        else:
            head = "📐 " + ("줄인 사본" if ratio < SMALLER else "더 큰 사진" if ratio > 1 / SMALLER else "크기가 조금 다른 사본")
        parts = [head, spec, *facts]
        kind = picture
    else:
        head = {"shape": "가로세로 비율이 다름 (잘라 냈거나 다른 사진)", "other": "그림이 다름"}.get(
            picture, "그림 비교 중…" if pending else "원본을 읽지 못해 그림을 비교하지 못함")
        if p["media_type"] != "image":
            head = "동영상"
        parts = [head, spec, _gap_text(ref, p), *_named_folders(ref, p)]
        kind = "other"
    if p["mine"]:
        parts.append("✏️ 직접 쓴 설명·태그 있음")
    return {"kind": kind, "text": " · ".join(parts), "ref": ref["id"], "pending": pending}


def burst_notes(checks, frames):
    """연속으로 찍은 사진의 설명: 첫 장부터 얼마나 지났는지. 앞 사진과 그림이 같으면 그것도 알려 줍니다."""
    out = {}
    for i, p in enumerate(frames):
        text = "첫 장"
        if i:
            sec, fine = _gap(frames[0], p)
            text = (f"+{sec:.1f}초" if fine else f"+{sec:.0f}초") if sec >= 0.05 else "첫 장과 같은 초에 찍음"
        kind = "frame"
        if any(compare(checks, q, p)[0] == "same" for q in frames[:i]):
            text, kind = f"{text} · 앞 사진과 그림 같음", "same"
        out[p["id"]] = {"kind": kind, "text": f"{text} · {photo_spec_text(p)}", "ref": None, "pending": False}
    return out


def group_notes(checks, photos, frame_ids, extra_ids, best_id, burst):
    """한 묶음의 사진별 설명 {id: note}. photos: load() 결과."""
    if not burst:
        return {pid: note(checks, photos[best_id], photos[pid]) for pid in frame_ids}
    frames = [photos[pid] for pid in frame_ids]
    out = burst_notes(checks, frames)
    for pid in extra_ids:   # 딸린 사진은 가장 비슷한 장면과 비교합니다
        p = photos[pid]
        near = min(frames, key=lambda f: (heic_pairs._distance(f, p) if f["phash"] and p["phash"] else 64,
                                          f["taken_at"] != p["taken_at"], f["id"]))
        n = note(checks, near, p)
        out[pid] = {**n, "text": f"{frame_ids.index(near['id']) + 1}번째 장과 비교: {n['text']}"}
    return out


def drop_smaller_copies(conn, rows):
    """더 큰 사진이 함께 있는 줄인 사본을 뺀 목록 (선명도 점수는 줄인 사본이 더 높게 나와 추천이 뒤바뀝니다)."""
    ids = [r["id"] for r in rows]
    marks = ",".join("?" * len(ids))
    near = {frozenset(r) for r in conn.execute(
        f"SELECT a, b FROM photo_similar_pairs WHERE distance <= ? AND a IN ({marks}) AND b IN ({marks})",
        (COPY_DISTANCE, *ids, *ids))}
    return [r for r in rows if not any(
        _pixels(r) < _pixels(q) * SMALLER and frozenset((r["id"], q["id"])) in near for q in rows)]


def same_candidates(conn, allowed_ids):
    """그림이 같은지 비교해 볼 쌍 [(a, b)]. 크기가 같고, 이어서 찍은 다른 컷이 아닌 것만 고릅니다."""
    found = conn.execute(
        """SELECT s.a, s.b, s.distance, a.taken_at AS ta, b.taken_at AS tb, a.size_bytes AS sa, b.size_bytes AS sb
           FROM photo_similar_pairs s JOIN photos a ON a.id = s.a JOIN photos b ON b.id = s.b
           WHERE s.distance <= ? AND COALESCE(a.media_type, 'image') = 'image' AND COALESCE(b.media_type, 'image') = 'image'
             AND min(a.width, a.height) = min(b.width, b.height) AND max(a.width, a.height) = max(b.width, b.height)
             AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = a.id AND f.missing = 0)
             AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = b.id AND f.missing = 0)
           ORDER BY s.distance, s.a, s.b""", (COPY_DISTANCE,)).fetchall()
    keep = []
    for r in found:
        if r["a"] not in allowed_ids or r["b"] not in allowed_ids:
            continue
        moved = len(r["ta"] or "") >= 19 and len(r["tb"] or "") >= 19 and r["ta"][:19] != r["tb"][:19]
        if moved and abs((r["sa"] or 0) - (r["sb"] or 0)) > SAME_BYTES * (r["sa"] or 1):
            continue
        keep.append(r)
    photos, pairs = load(conn, [i for r in keep for i in (r["a"], r["b"])]), []
    for r in keep:
        a, b = photos[r["a"]], photos[r["b"]]
        if a["time"] and a["time"] == b["time"] and None not in (a["subsec"], b["subsec"]) and a["subsec"] != b["subsec"]:
            continue   # 1초 안에 이어 찍은 다른 컷
        pairs.append((a, b))
    # 📎 HEIC·JPG 짝 화면에서 '확인 필요'(보기 회전·JPG 에만 있는 정보 등)로 보는 짝은
    # 여기서 '그림 같음 → 정리 추천'으로 반대로 보여 주지 않습니다 (두 화면 판정 통일).
    if any((a["format"] == "HEIF") != (b["format"] == "HEIF") for a, b in pairs):
        blocked = heic_pairs.check_pair_keys(conn)
        pairs = [(a, b) for a, b in pairs if frozenset((a["id"], b["id"])) not in blocked]
    return pairs


def same_groups(checks, pairs):
    """그림이 같은 사진끼리만 모은 묶음 (최근 것부터)과 아직 비교하지 않은 쌍."""
    links, photos, pending = photo_burst._Links(), {}, []
    for a, b in pairs:
        picture, _, unchecked = compare(checks, a, b)
        if picture == "same":
            links.join(a["id"], b["id"])
            photos.update({a["id"]: a, b["id"]: b})
        elif unchecked:
            pending.append((a, b))
    members = defaultdict(list)
    for pid in photos:
        members[links.find(pid)].append(photos[pid])
    groups = [sorted(g, key=lambda p: (p["taken_at"] is None, p["taken_at"] or "", p["id"])) for g in members.values()]
    groups.sort(key=lambda g: (max(p["taken_at"] or "" for p in g), g[0]["id"]), reverse=True)
    return groups, pending


def heic_of_two(photos):
    """사진 두 장 가운데 한 장만 HEIC 이면 그 id, 아니면 None (세 장 이상이거나 동영상이 있으면 None)."""
    heic = [p["id"] for p in photos if p["format"] == "HEIF"]
    return heic[0] if len(photos) == 2 and len(heic) == 1 and all(p["media_type"] == "image" for p in photos) else None


def best_keep(photos, liked=()):
    """비슷한 사진 묶음에서 남길 대표 id — 모든 보기(전체·연속·그 밖·그림 같은 사본)에 같은 규칙을 씁니다.
    좋아요 → 직접 쓴 설명·제목·태그 → HEIC → 고해상도(촬영 시각 있음) 원본 JPG → 줄인 사본 순.
    같은 단계에서는 선명도·노출·해상도 품질 점수 → 촬영 시각 → 위치 → 촬영 정보 → 용량 → id 순입니다.
    '충돌·편집·회전' 안전장치는 photo_diff.same_candidates / cleanup 쪽에서 그대로 막습니다."""
    if not photos:
        return None
    liked = set(liked or ())
    max_px = max((_pixels(p) for p in photos if p.get("media_type", "image") == "image"), default=0)
    sharpness = [p.get("sharpness") for p in photos if p.get("sharpness") is not None]
    max_sharp = max(sharpness) if sharpness else 0

    def tier(p):
        if p.get("media_type", "image") != "image":
            return -1
        if p.get("format") == "HEIF":
            return 3
        px = _pixels(p)
        if max_px and px < max_px * SMALLER:
            return 0                      # 줄인 사본
        if _time(p) is not None:
            return 2                      # 고해상도(날짜 있음) 원본
        return 1                          # 고해상도지만 촬영 시각 없음

    def quality(p):
        s = p.get("sharpness")
        if s is None or not max_sharp or not max_px:
            return 0.0
        return s / max_sharp - 1.5 * (p.get("clipped_ratio") or 0) + 0.15 * (_pixels(p) / max_px)

    def key(p):
        return (p["id"] in liked, bool(p.get("mine")), tier(p), _time(p) is not None, quality(p),
                p.get("gps_latitude") is not None, len(p.get("exif_json") or ""), p.get("size_bytes") or 0, -p["id"])

    return max(photos, key=key)["id"]


def best_same(photos, liked):
    """그림이 같은 사본 묶음의 대표. 크기가 같은 JPG 끼리는 화질 차이가 없으므로
    좋아요 → 직접 쓴 설명·태그 → 촬영 시각 → 위치 → 이름 붙인 폴더 → 촬영 정보가 많은(파일이 큰) 것 → 먼저 등록된 것 순이고,
    그 밖에는 best_keep 과 같습니다. 자동 정리(photo_auto_dedupe 규칙 3)와 화면 추천이 함께 씁니다."""
    if not photos or len({_shape(p) for p in photos}) > 1 or any(p["format"] not in heic_pairs.JPG_FORMATS for p in photos):
        return best_keep(photos, liked)

    def named(p):
        names = (f.rpartition("/")[2] for f in p["folders"])
        return any(n and not heic_pairs._DATE_FOLDER.match(n) for n in names)

    return max(photos, key=lambda p: (p["id"] in liked, bool(p["mine"]), _time(p) is not None, p["taken_at"] is not None,
                                      p["gps_latitude"] is not None, named(p), p["size_bytes"] or 0, -p["id"]))["id"]


def best_of(checks, photos, liked=()):
    """화면의 추천 대표: 모두 그림이 같으면 best_same, 아니면 best_keep."""
    first = photos[0] if photos else None
    if len(photos) > 1 and all(compare(checks, first, p)[0] == "same" for p in photos[1:]):
        return best_same(photos, liked)
    return best_keep(photos, liked)


def find_new_copies(conn, source_path, budget=60.0):
    """스캔 끝에 부릅니다: 아직 비교하지 않은 후보의 그림을 비교하고, 그림이 같은 사본을 자동 처리 기록에 남깁니다.
    사진은 옮기지 않습니다. budget 초를 넘으면 멈추고 나머지는 다음 스캔에서 이어 합니다. (비교한 수, 찾은 수, 남은 수)"""
    live = {r[0] for r in conn.execute("SELECT DISTINCT photo_id FROM photo_files WHERE missing = 0")}
    todo = same_groups(load_checks(conn), same_candidates(conn, live))[1]
    if not todo:
        return 0, 0, 0
    todo.sort(key=lambda p: max(p[0]["id"], p[1]["id"]), reverse=True)   # 새로 들어온 사진부터
    done = heic_pairs.check_pairs(conn, [pair_order(a, b) for a, b in todo], source_path, budget)
    checks = load_checks(conn)
    entries = []
    for a, b in todo[:done]:
        if compare(checks, a, b)[0] != "same":
            continue
        old, new = sorted((a, b), key=lambda p: p["id"])
        paths = [conn.execute("SELECT rel_path FROM photo_files WHERE photo_id = ? AND missing = 0 ORDER BY id LIMIT 1",
                              (p["id"],)).fetchone() for p in (new, old)]
        entries.append((SAME_ACTION, new["id"], new["sha256"], paths[0] and paths[0][0],
                        f"#{old['id']} {paths[1][0] if paths[1] else ''} 과(와) 그림이 같음"))
    pix.with_db_retry(conn, lambda: pix.record_auto_log_many(conn, entries), immediate=True, commit=True)
    return done, len(entries), len(todo) - done


def new_copies(conn, now=None):
    """스캔이 최근에 찾은 사본 가운데 아직 둘 다 남아 있는 사진 수와 마지막 기록 번호 (알림용, 민감·숨김 사진 제외)."""
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=NOTICE_DAYS)).isoformat()
    rows = conn.execute("SELECT id, photo_id, detail FROM photo_auto_log WHERE action = ? AND created_at >= ?",
                        (SAME_ACTION, since)).fetchall()
    pairs = [(r["photo_id"], int(m[1])) for r in rows if (m := re.match(r"#(\d+) ", r["detail"]))]
    shown = set()
    for chunk in heic_pairs._chunks({i for p in pairs for i in p}):
        shown |= {r[0] for r in conn.execute(
            f"""SELECT p.id FROM photos p WHERE p.id IN ({','.join('?' * len(chunk))})
                AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)
                AND NOT EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 AND (fl.sensitive = 1 OR fl.hidden = 1))""",
            chunk)}
    return len({new for new, old in pairs if new in shown and old in shown}), max((r["id"] for r in rows), default=0)
