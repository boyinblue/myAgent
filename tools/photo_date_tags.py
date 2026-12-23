#!/usr/bin/env python3
"""📅 양력 기념일 자동 태그 (photo_date_tags.py)

사진의 촬영일(photos.taken_at, 예: "2024-05-05T12:30:00")에서 월·일(MM-DD)을 읽어,
date_tag_rules 에 켜진 규칙(예: 05-05 → 어린이날)이 있으면 photo_tags(sha256, tag, source='date_auto')에
태그를 붙입니다.

- 규칙은 이 기기의 로컬 DB(photo_index.db) 의 date_tag_rules 테이블에만 저장됩니다 (Git 에 올리지 않음).
- 기본값은 공용 양력 기념일 11개이고, 가족 생일처럼 개인 날짜는 관리자가 대시보드에서 자유롭게 추가·삭제·토글합니다.
- 이미 같은 태그가 다른 출처(source='user' · 'ai' 등)로 있으면 그대로 둡니다 (건드리지 않음).
- 이미 source='date_auto' 로 붙어 있으면 다시 넣지 않습니다 (멱등성).
- 규칙을 끄거나 지우면 그 규칙이 자동으로 붙였던 source='date_auto' 태그만 뺍니다.
  사람이 직접 붙인 태그(source='user')·민감/숨김 같은 photo_flags·다른 태그는 절대 건드리지 않습니다.
- taken_at 의 날짜는 대시보드의 날짜 보기(PHOTO_DAY_SQL = substr(taken_at, 1, 10))와 같이
  저장된 값의 앞 10자리(YYYY-MM-DD, 한국에서 찍은 사진은 KST 현지 날짜)를 씁니다.

이 모듈은 photo_index.py 와 서로 import 하지 않도록 independent 하게 두었습니다.
(photo_index.py 가 이 모듈을 import 합니다.)
"""

import re
import sqlite3
from datetime import datetime, timezone

SOURCE = "date_auto"
TAG_MAX = 40

# 공용 양력 기념일 기본값 (월, 일, 태그) — 코드에 개인 날짜(가족 생일 등)는 넣지 않습니다.
DEFAULT_DATE_TAG_RULES = (
    (1, 1, "신정"),
    (3, 1, "삼일절"),
    (5, 5, "어린이날"),
    (5, 8, "어버이날"),
    (6, 6, "현충일"),
    (8, 15, "광복절"),
    (10, 3, "개천절"),
    (10, 9, "한글날"),
    (12, 24, "크리스마스이브"),
    (12, 25, "크리스마스"),
    (12, 31, "연말"),
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS date_tag_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    month INTEGER NOT NULL,             -- 1~12
    day INTEGER NOT NULL,               -- 1~31 (달력에 있는 날짜만)
    tag TEXT NOT NULL,                  -- 붙일 태그 (다른 태그와 같게 소문자로 보관)
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE(month, day, tag)
);
CREATE INDEX IF NOT EXISTS idx_date_tag_rules_md ON date_tag_rules(month, day);
"""

_UNSET = object()
_MD_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_DATE_HEAD_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
COMMIT_BATCH = 500     # 대량 일괄 적용 때 한 번에 커밋하는 변경 수 (DB 락 장기 점유 방지)


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record_history(conn, photo_id, event_type, *, actor=None, detail=None, sha256=None):
    """photo_history 한 줄을 남깁니다 (실패해도 본 작업을 깨뜨리지 않음. 커밋은 부르는 쪽이 합니다)."""
    try:
        if photo_id is None:
            return False
        conn.execute(
            "INSERT INTO photo_history (photo_id, sha256, event_type, actor, model, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (int(photo_id), sha256, str(event_type), actor, None, detail, datetime.now().timestamp()))
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 규칙 값 다듬기 · 검증

def _to_int(value, label):
    if isinstance(value, bool):
        raise ValueError(f"{label}은 숫자여야 합니다")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise ValueError(f"{label}은 숫자여야 합니다")
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    raise ValueError(f"{label}은 숫자여야 합니다")


def normalize_rule_date(month, day):
    """(month, day) 를 검증해 (1~12, 달력에 있는 일) 로 돌려줍니다. 잘못되면 ValueError."""
    mo = _to_int(month, "월")
    d = _to_int(day, "일")
    if not 1 <= mo <= 12:
        raise ValueError("월은 1~12 사이여야 합니다")
    # 2024년은 윤년이라 2월 29일을 허용합니다. 02-30 · 13-01 같은 값은 거부합니다.
    try:
        datetime(2024, mo, d)
    except ValueError:
        raise ValueError(f"달력에 없는 날짜입니다: {mo:02d}-{d:02d}") from None
    return mo, d


def normalize_rule_tag(raw):
    """규칙 태그를 다듬습니다 (앞의 # · 앞뒤 공백 제거, 소문자 — 사용자 태그와 같은 규칙). 비었으면 ValueError."""
    if not isinstance(raw, str):
        raise ValueError("태그는 글자여야 합니다")
    tag = " ".join(raw.strip().lstrip("#").split()).lower()
    if not tag:
        raise ValueError("태그가 비어 있습니다")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in tag):
        raise ValueError("태그에 제어 문자를 쓸 수 없습니다")
    if len(tag) > TAG_MAX:
        raise ValueError(f"태그는 {TAG_MAX}자 이하로 입력하세요")
    return tag


def format_md(month, day):
    return f"{int(month):02d}-{int(day):02d}"


def date_md_from_taken_at(taken_at):
    """photos.taken_at 에서 (월, 일) 을 읽습니다. 없거나 잘못됐으면 None.

    taken_at 저장 포맷: EXIF DateTimeOriginal 의 ISO 값 "YYYY-MM-DDTHH:MM:SS" (+오프셋이 있으면 뒤에 붙음)
    또는 날짜만 "YYYY-MM-DD". 대시보드의 날짜 보기와 같이 앞 10자리(YYYY-MM-DD)를 그 사진의 날짜로 봅니다.
    """
    if taken_at is None:
        return None
    text = str(taken_at).strip()
    m = _DATE_HEAD_RE.match(text)
    if not m:
        return None
    mo, d = int(m.group(2)), int(m.group(3))
    try:
        datetime(2024, mo, d)    # 달력에 있는 날짜인지 (2월 29일 허용)
    except ValueError:
        return None
    return mo, d


# ---------------------------------------------------------------- date_tag_rules 테이블

def _ensure_table(conn):
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS date_tag_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month INTEGER NOT NULL,
            day INTEGER NOT NULL,
            tag TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            UNIQUE(month, day, tag)
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_date_tag_rules_md ON date_tag_rules(month, day)")
    except sqlite3.Error:
        raise


def _ever_seeded(conn):
    """date_tag_rules 에 한 번이라도 행이 들어간 적이 있나 (AUTOINCREMENT 의 sqlite_sequence).
    사용자가 규칙을 모두 지워도 다시 기본값을 채워 넣지 않게 하려고 봅니다."""
    try:
        return conn.execute("SELECT 1 FROM sqlite_sequence WHERE name = 'date_tag_rules'").fetchone() is not None
    except sqlite3.OperationalError:
        return False


def ensure_date_tag_rules(conn):
    """date_tag_rules 테이블을 만들고, 한 번도 쓴 적이 없을 때만(비어 있고 시퀀스도 없을 때) 기본 11개를 넣습니다.
    넣은 기본 규칙 수(0 이면 그대로)를 돌려줍니다. 커밋은 부르는 쪽이 합니다."""
    _ensure_table(conn)
    count = conn.execute("SELECT COUNT(*) FROM date_tag_rules").fetchone()[0]
    if count == 0 and not _ever_seeded(conn):
        ts = _now_iso()
        conn.executemany(
            "INSERT OR IGNORE INTO date_tag_rules (month, day, tag, enabled, created_at) VALUES (?, ?, ?, 1, ?)",
            [(m, d, t, ts) for m, d, t in DEFAULT_DATE_TAG_RULES])
        return len(DEFAULT_DATE_TAG_RULES)
    return 0


def _rule_dict(row, *, date=None, tagged_photos=None, matched_photos=None):
    md = date or format_md(row["month"], row["day"])
    out = {
        "id": row["id"],
        "month": int(row["month"]),
        "day": int(row["day"]),
        "date": md,
        "tag": row["tag"],
        "enabled": int(row["enabled"] or 0),
        "created_at": row["created_at"],
    }
    if tagged_photos is not None:
        out["tagged_photos"] = int(tagged_photos)
    if matched_photos is not None:
        out["matched_photos"] = int(matched_photos)
    return out


def list_date_tag_rules(conn):
    """규칙 목록 + 규칙별 자동 태그 부여 장수 · 해당 날짜 사진 수 (읽기 전용에 가깝지만 첫 호출 때 기본 시드)."""
    seeded = ensure_date_tag_rules(conn)
    if seeded:
        conn.commit()
    rules = conn.execute(
        "SELECT id, month, day, tag, enabled, created_at FROM date_tag_rules ORDER BY month, day, id").fetchall()
    auto_counts = {}
    if rules:
        try:
            for r in conn.execute(
                    """SELECT substr(p.taken_at, 6, 5) AS md, t.tag AS tag, COUNT(*) AS n
                         FROM photo_tags t JOIN photos p ON p.sha256 = t.sha256
                        WHERE t.source = ? AND p.taken_at IS NOT NULL AND TRIM(p.taken_at) != ''
                        GROUP BY md, tag""", (SOURCE,)):
                auto_counts[(r["md"], r["tag"])] = r["n"]
        except sqlite3.OperationalError:
            auto_counts = {}
    matched_counts = {}
    for r in conn.execute(
            """SELECT substr(taken_at, 6, 5) AS md, COUNT(*) AS n FROM photos
                WHERE taken_at IS NOT NULL AND TRIM(taken_at) != '' GROUP BY md"""):
        matched_counts[r["md"]] = r["n"]
    total_auto = conn.execute("SELECT COUNT(*) FROM photo_tags WHERE source = ?", (SOURCE,)).fetchone()[0]
    auto_photos = conn.execute(
        "SELECT COUNT(DISTINCT sha256) FROM photo_tags WHERE source = ?", (SOURCE,)).fetchone()[0]
    out = []
    for row in rules:
        md = format_md(row["month"], row["day"])
        out.append(_rule_dict(row, date=md, tagged_photos=auto_counts.get((md, row["tag"]), 0),
                              matched_photos=matched_counts.get(md, 0)))
    return {"rules": out, "rule_count": len(out),
            "auto_tagged_photos": int(auto_photos), "auto_tagged_tags": int(total_auto)}


def add_date_tag_rule(conn, month, day, tag):
    """규칙을 추가합니다. 잘못된 날짜·태그이거나 같은 날짜·태그 규칙이 이미 있으면 ValueError. 커밋합니다."""
    mo, d = normalize_rule_date(month, day)
    clean = normalize_rule_tag(tag)
    ensure_date_tag_rules(conn)
    dup = conn.execute(
        "SELECT id, month, day, tag, enabled, created_at FROM date_tag_rules WHERE month = ? AND day = ? AND tag = ?",
        (mo, d, clean)).fetchone()
    if dup is not None:
        raise ValueError(f"이미 같은 규칙이 있습니다: {format_md(mo, d)} → {clean}")
    cur = conn.execute(
        "INSERT INTO date_tag_rules (month, day, tag, enabled, created_at) VALUES (?, ?, ?, 1, ?)",
        (mo, d, clean, _now_iso()))
    conn.commit()
    row = conn.execute(
        "SELECT id, month, day, tag, enabled, created_at FROM date_tag_rules WHERE id = ?",
        (cur.lastrowid,)).fetchone()
    return _rule_dict(row)


def _remove_rule_applied_tags(conn, rule, *, actor="자동"):
    """그 규칙이 source='date_auto' 로 붙였던 태그(같은 날짜 MM-DD · 같은 태그)만 뺍니다.
    source='user' 등 다른 출처의 태그는 절대 건드리지 않습니다. 뺀 태그 수를 돌려줍니다."""
    md = format_md(rule["month"], rule["day"])
    rows = conn.execute(
        """SELECT p.id AS photo_id, p.sha256 AS sha256
             FROM photos p JOIN photo_tags t ON t.sha256 = p.sha256
            WHERE t.tag = ? AND t.source = ? AND substr(p.taken_at, 6, 5) = ?""",
        (rule["tag"], SOURCE, md)).fetchall()
    removed = 0
    for r in rows:
        cur = conn.execute("DELETE FROM photo_tags WHERE sha256 = ? AND tag = ? AND source = ?",
                           (r["sha256"], rule["tag"], SOURCE))
        if cur.rowcount:
            removed += cur.rowcount
            _record_history(conn, r["photo_id"], "tag_updated", actor=actor, sha256=r["sha256"],
                            detail=f"#{rule['tag']} 제거 (기념일 규칙: {md})")
    return removed


def delete_date_tag_rule(conn, rule_id, *, actor="자동"):
    """규칙을 지우고, 그 규칙이 자동으로 붙였던 source='date_auto' 태그만 뺍니다. 없으면 None. 커밋합니다."""
    ensure_date_tag_rules(conn)
    row = conn.execute("SELECT id, month, day, tag, enabled, created_at FROM date_tag_rules WHERE id = ?",
                       (rule_id,)).fetchone()
    if row is None:
        return None
    conn.execute("DELETE FROM date_tag_rules WHERE id = ?", (rule_id,))
    removed = _remove_rule_applied_tags(conn, row, actor=actor)
    conn.commit()
    return {"deleted": rule_id, "month": int(row["month"]), "day": int(row["day"]),
            "date": format_md(row["month"], row["day"]), "tag": row["tag"], "removed_tags": removed}


def set_date_tag_rule_enabled(conn, rule_id, enabled, *, actor="자동"):
    """규칙을 켜거나 끕니다. 끄면 그 규칙이 자동으로 붙였던 date_auto 태그를 빼고,
    켜면 그 규칙을 지금 사진들에 바로 적용합니다. 없으면 None. 커밋합니다."""
    ensure_date_tag_rules(conn)
    row = conn.execute("SELECT id, month, day, tag, enabled, created_at FROM date_tag_rules WHERE id = ?",
                       (rule_id,)).fetchone()
    if row is None:
        return None
    flag = 1 if enabled else 0
    conn.execute("UPDATE date_tag_rules SET enabled = ? WHERE id = ?", (flag, rule_id))
    conn.commit()
    out = {"rule_id": rule_id, "month": int(row["month"]), "day": int(row["day"]),
           "date": format_md(row["month"], row["day"]), "tag": row["tag"], "enabled": flag}
    if not flag:
        out["removed_tags"] = _remove_rule_applied_tags(conn, row, actor=actor)
        conn.commit()
    else:
        res = apply_date_tags(conn, rule_ids=[rule_id], actor=actor)
        out["apply"] = res
    return out


# ---------------------------------------------------------------- 자동 태그 붙이기

def _active_rules_by_day(conn, rule_ids=None):
    sql = "SELECT id, month, day, tag FROM date_tag_rules WHERE enabled = 1"
    params = []
    if rule_ids:
        ids = [int(x) for x in rule_ids]
        sql += f" AND id IN ({','.join('?' * len(ids))})"
        params += ids
    rules = conn.execute(sql + " ORDER BY month, day, id", params).fetchall()
    by_day = {}
    for r in rules:
        by_day.setdefault((int(r["month"]), int(r["day"])), []).append(r)
    return rules, by_day


def apply_date_tags(conn, *, dry_run=False, rule_ids=None, actor="자동"):
    """켜진 기념일 규칙을 지금 인덱싱된 사진 전체(촬영일이 있는 사진)에 적용합니다.

    - taken_at 의 MM-DD 가 규칙과 일치하는 사진에 photo_tags(source='date_auto') 를 INSERT OR IGNORE 로 넣습니다.
    - 이미 같은 태그가 source='user' 등으로 있으면 그대로 두고 conflicts 로 셉니다.
    - 이미 source='date_auto' 로 있으면 다시 넣지 않고 already_tagged 로 셉니다 (멱등).
    - dry_run=True 면 DB 를 바꾸지 않고 숫자만 돌려줍니다.
    반환: {rules_checked, matched_photos, tagged, photos_tagged, already_tagged, conflicts,
           by_tag, by_rule, samples}
    """
    seeded = ensure_date_tag_rules(conn)
    if seeded:
        conn.commit()
    rules, by_day = _active_rules_by_day(conn, rule_ids=rule_ids)
    result = {"rules_checked": len(rules), "matched_photos": 0, "tagged": 0, "photos_tagged": 0,
              "already_tagged": 0, "conflicts": 0, "by_tag": {}, "by_rule": [], "samples": []}
    per_rule = {r["id"]: {"id": r["id"], "month": int(r["month"]), "day": int(r["day"]),
                          "date": format_md(r["month"], r["day"]), "tag": r["tag"],
                          "matched_photos": 0, "tagged": 0, "already_tagged": 0, "conflicts": 0}
                for r in rules}
    if not rules:
        return result
    mds = sorted({format_md(m, d) for (m, d) in by_day})
    rows = conn.execute(
        f"""SELECT id, sha256, taken_at FROM photos
             WHERE taken_at IS NOT NULL AND TRIM(taken_at) != ''
               AND substr(taken_at, 6, 5) IN ({','.join('?' * len(mds))})""", mds).fetchall()
    matched = set()
    new_photos = set()
    by_tag = {}
    pending = 0
    for ph in rows:
        md = date_md_from_taken_at(ph["taken_at"])
        if md is None or md not in by_day:
            continue
        md_text = format_md(*md)
        sha = ph["sha256"]
        matched.add(ph["id"])
        existing = {r["tag"]: r["source"] for r in conn.execute(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}
        for rule in by_day[md]:
            tag = rule["tag"]
            stat = per_rule[rule["id"]]
            stat["matched_photos"] += 1
            src = existing.get(tag)
            if src is not None:
                if src == SOURCE:
                    result["already_tagged"] += 1
                    stat["already_tagged"] += 1
                else:
                    result["conflicts"] += 1
                    stat["conflicts"] += 1
                continue
            result["tagged"] += 1
            stat["tagged"] += 1
            new_photos.add(ph["id"])
            by_tag[tag] = by_tag.get(tag, 0) + 1
            if len(result["samples"]) < 20:
                result["samples"].append({"photo_id": ph["id"], "sha256": sha, "date": md_text, "tag": tag})
            if dry_run:
                existing[tag] = SOURCE
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)", (sha, tag, SOURCE))
            existing[tag] = SOURCE
            if cur.rowcount:
                _record_history(conn, ph["id"], "auto_tagged", actor=actor, sha256=sha,
                                detail=f"#{tag} (기념일: {md_text})")
                pending += 1
                if pending >= COMMIT_BATCH:
                    conn.commit()
                    pending = 0
    if not dry_run:
        conn.commit()
    result["matched_photos"] = len(matched)
    result["photos_tagged"] = len(new_photos)
    result["by_tag"] = by_tag
    result["by_rule"] = [per_rule[r["id"]] for r in rules]
    return result


def sync_photo_date_tags(conn, photo_id, taken_at=_UNSET, sha256=_UNSET, *, actor="자동"):
    """사진 한 장의 촬영일(MM-DD)에 맞게 source='date_auto' 태그를 맞춥니다 (새 사진 · 촬영일 변경 때).

    - 새 촬영일에 맞는 활성 규칙 태그를 붙입니다 (이미 같은 태그가 어떤 출처로든 있으면 그대로 둠).
    - 지난 날짜의 규칙 때문에 붙어 있던 source='date_auto' 태그 가운데 지금 규칙에 없는 것은 뺍니다.
      (다른 출처 source='user' · 'ai' 태그는 건드리지 않음)
    커밋은 부르는 쪽이 합니다 (index_file · 대시보드 트랜잭션 안에서).
    반환: {"added": [...], "removed": [...], "kept": [...]}
    """
    ensure_date_tag_rules(conn)
    if taken_at is _UNSET or sha256 is _UNSET:
        row = conn.execute("SELECT sha256, taken_at FROM photos WHERE id = ?", (int(photo_id),)).fetchone()
        if row is None:
            return {"added": [], "removed": [], "kept": []}
        if sha256 is _UNSET:
            sha256 = row["sha256"]
        if taken_at is _UNSET:
            taken_at = row["taken_at"]
    md = date_md_from_taken_at(taken_at)
    active_tags = []
    if md is not None:
        active_tags = [r["tag"] for r in conn.execute(
            "SELECT tag FROM date_tag_rules WHERE enabled = 1 AND month = ? AND day = ? ORDER BY id", md)]
    active_set = set(active_tags)
    current_auto = [r["tag"] for r in conn.execute(
        "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = ? ORDER BY rowid", (sha256, SOURCE))]
    removed = []
    for tag in current_auto:
        if tag in active_set:
            continue
        cur = conn.execute("DELETE FROM photo_tags WHERE sha256 = ? AND tag = ? AND source = ?",
                           (sha256, tag, SOURCE))
        if cur.rowcount:
            removed.append(tag)
            _record_history(conn, photo_id, "tag_updated", actor=actor, sha256=sha256,
                            detail=f"#{tag} 제거 (기념일 자동 태그)")
    existing = {r["tag"]: r["source"] for r in conn.execute(
        "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha256,))}
    md_text = format_md(*md) if md else ""
    added = []
    for tag in active_tags:
        if tag in existing:
            continue
        cur = conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                           (sha256, tag, SOURCE))
        existing[tag] = SOURCE
        if cur.rowcount:
            added.append(tag)
            _record_history(conn, photo_id, "auto_tagged", actor=actor, sha256=sha256,
                            detail=f"#{tag} (기념일: {md_text})")
    kept = [t for t in active_tags if t not in added]
    return {"added": added, "removed": removed, "kept": kept}
