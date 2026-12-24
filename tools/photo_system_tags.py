#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🏷️ 정형 시스템 태그 레지스트리 (photo_system_tags.py)

대시보드가 시스템 차원에서 붙이고 관리하는 정형 태그 3종의 이름·별칭·정규화 규칙을 한곳에 모읍니다.

1. 파일손상         (key: damaged)         — photos.error 에 실제 오류가 있는 사진과 자동 동기화
                                             (source='system'). 수동으로 켜고 끌 수도 있습니다.
2. AI생성           (key: ai_generated)    — AI 로 만든 이미지·동영상. 'ai생성' · 'AI 생성' 등은 같은 태그로 모읍니다.
3. 인물라벨링금지   (key: no_face_label)   — 이 사진은 얼굴·인물 라벨링 대상에서 뺍니다 (사진 단위).
                                             예전 이름 '라벨링금지' 는 별칭으로 계속 호환합니다.

- 사람이 직접 입력한 태그(대시보드 설명·태그 저장, 일괄 태그, API)는 normalize_tag 를 거쳐
  정형 태그는 위 정식 이름으로, 나머지 태그는 예전처럼 소문자·공백 정리 형태로 저장됩니다.
- AI 가 붙인 태그 '손상'(사물이 손상된 사진일 수 있음)은 '파일손상' 과 합치지 않습니다.
  TAG_ALIASES 에도 '손상' 을 넣지 않으며, 백필도 '손상' 행은 건드리지 않습니다.
- 이 모듈은 photo_index.py · photo_faces.py · photo_ai.py 가 import 하므로 다른 모듈을 import 하지 않습니다.
"""

import argparse
import json
import sqlite3
import sys

TAG_MAX = 40
TAG_DAMAGED = "파일손상"
TAG_AI_GENERATED = "AI생성"
TAG_NO_FACE_LABEL = "인물라벨링금지"

# 화면·API·필터가 공유하는 정식 이름 (key → 정식 태그)
CANONICAL_SYSTEM_TAGS = {
    "damaged": TAG_DAMAGED,
    "ai_generated": TAG_AI_GENERATED,
    "no_face_label": TAG_NO_FACE_LABEL,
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
}

# 손상 tag(사물 손상 사진)는 정형 태그가 아닙니다 — 절대 합치지 않습니다.
UNTOUCHED_SIMILAR_TAG = "손상"

# 파일손상 자동 태그의 출처
DAMAGED_SOURCE = "system"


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
    """정형 시스템 태그 3종의 이 사진 상태 — 화면의 원클릭 토글 칩에 그대로 씁니다.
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


def main(argv=None):
    ap = argparse.ArgumentParser(description="정형 시스템 태그(파일손상·AI생성·인물라벨링금지) 백필 도구")
    ap.add_argument("command", choices=["backfill", "show"], help="backfill: 백필 실행, show: 지금 집계만")
    ap.add_argument("--db", required=True, help="photo_index.db 경로")
    ap.add_argument("--dry-run", action="store_true", help="변경 없이 결과만 확인")
    ap.add_argument("--manifest", help="처리 내역 JSON 저장 경로")
    args = ap.parse_args(argv)
    conn = sqlite3.connect(args.db, timeout=60)
    try:
        conn.execute("PRAGMA busy_timeout = 60000")
        if args.command == "show":
            print(json.dumps(_before_counts(conn), ensure_ascii=False, indent=2))
            for row in conn.execute(
                    "SELECT tag, source, COUNT(*) FROM photo_tags WHERE tag IN (?, ?, ?, ?, ?, ?) "
                    "GROUP BY tag, source ORDER BY tag, source",
                    (TAG_DAMAGED, TAG_AI_GENERATED, TAG_NO_FACE_LABEL, "ai생성", "라벨링금지",
                     UNTOUCHED_SIMILAR_TAG)):
                print(f"  {row[0]} | {row[1]} | {row[2]}")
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
