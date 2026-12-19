#!/usr/bin/env python3
"""아카이브의 '비추억 글'(착장·쇼핑·리뷰·구매처·정보성 메모·할인/행사·공지 등) 후보를 AI로 찾아 숨김 처리합니다.

- 사용자가 이미 직접 숨김(🚫 숨김, posts.is_hidden=1)으로 처리한 글을 few-shot 예시로 삼아,
  아직 숨기지 않은 글 중에서 '추억과 무관한' 글을 골라 냅니다.
- 결과는 제목·판별 사유·신뢰도(0~1)로 보여 줍니다. 기본은 미리보기(--dry-run)이고, DB 는 --apply 일 때만 바꿉니다.
- 모델은 tools/photo_ai.py 와 같은 설정을 씁니다:
  · engine=gemini (기본): .env 의 GEMINI_API_KEY + config.json photo_ai.gemini_models
  · engine=local: .env 의 LLM_DASHBOARD_TOKEN + config.json photo_ai.base_url (/chat/completions)
- 대시보드 Contents 탭의 '🧹 비추억 글 후보 찾기'도 이 모듈의 find_hide_candidates · set_posts_hidden 을 씁니다.

사용법:
    python tools/post_hide_ai.py                       # 미리보기 (최신 200개)
    python tools/post_hide_ai.py --limit 0             # 숨김 아닌 글 전체 살펴보기
    python tools/post_hide_ai.py --limit 300 --min-confidence 0.8
    python tools/post_hide_ai.py --apply               # 후보를 실제로 숨김 처리 (미리 보고 확인한 뒤에!)
    python tools/post_hide_ai.py --engine local        # LLM Dashboard 로컬 모델로
    python tools/post_hide_ai.py --ids 12,34,56        # 특정 글만 살펴보기
    python tools/post_hide_ai.py --json > candidates.json
"""

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import photo_ai  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = PROJECT_ROOT / "archive" / "archive_index.db"

DEFAULT_BATCH_SIZE = 20
DEFAULT_MIN_CONFIDENCE = 0.6
DEFAULT_CLI_LIMIT = 200
MAX_EXAMPLES = 16
BODY_EXCERPT = 360
TITLE_MAX = 160
REASON_MAX = 160
MAX_BULK_IDS = 500

TITLE_FILTER = "p.title IS NOT NULL AND p.title NOT IN ('', 'untitled', '제목 없음')"

# 네이버 블로그 글은 '비추억 글' 후보에서 항상 제외합니다 (직접 숨긴 글 is_hidden=1 은 few-shot 예시로 그대로 유지).
NAVER_BLOG_EXCLUSION_SQL = (
    "LOWER(COALESCE(p.platform, '')) NOT LIKE '%naver%' "
    "AND LOWER(COALESCE(p.url, '')) NOT LIKE '%blog.naver.com%'"
)


def is_naver_blog(platform, url=""):
    """네이버 블로그 글인지 판별합니다 (platform 에 naver 포함 또는 url 에 blog.naver.com 포함, 대소문자 무관)."""
    p = (platform or "").lower()
    u = (url or "").lower()
    return "naver" in p or "blog.naver.com" in u


HIDE_SYSTEM_PROMPT = (
    "너는 블로그·SNS 아카이브에서 '추억과 무관해서 숨길 글'을 가려내는 분류 도우미다. "
    "반드시 JSON 객체 하나만 출력한다."
)

HIDE_GUIDE = """아래 기준으로 글마다 '추억과 무관한 글'인지 판단한다.

[숨김 대상 — 추억과 무관]
- 착장·패션·코디·데일리룩·오오티디·신발·가방·액세서리·제품 소개
- 쇼핑·구매·구매처·가격·할인·쿠폰·공동구매·핫딜·행사·이벤트·공지·신청 안내·모집
- 제품 리뷰·사용기·체험단·협찬·광고·제휴·홍보
- 정보성 메모·팁·정리·방법·링크 모음·출처 저장·단순 스크랩·리포스트 (개인 경험·기억이 아닌 것)
- 업무·회사·기술·프로그램·설정·오류 해결·설치 기록처럼 개인적인 추억·일상 기록이 아닌 글
- 뉴스·시사·연예·정치·사회 이슈를 옮기거나 소개한 글
- 제목·내용 없이 링크·이미지·인용만 있는 글

[유지 대상 — 숨기지 않음]
- 가족·아이·부모·친구·지인과의 만남·행사·여행·나들이·모임·추억·기념일
- 음식·집밥·외식·카페·운동·산책·취미·일상·계절 느낌·집안일 같은 개인적인 경험 기록
- 생각·감상·다짐·일기·회고·꿈 이야기·책·영화 감상처럼 개인의 기억·마음이 담긴 글
- 사진과 함께 남긴 기록·후기여도 그날의 경험·추억이 중심이면 유지

[판단 규칙]
- 아래에 사용자가 직접 '숨김' 처리한 글 예시가 있으면 그 예시들과 비슷한 결의 글을 우선 숨김으로 본다.
- 애매하면 숨김으로 하지 말고 제외한다. 확신이 낮으면 confidence 를 낮게 적는다.
- 제목만이 아니라 본문 발췌·키워드·카테고리를 함께 보고 판단한다.
- reason 은 왜 추억과 무관한지 한국어로 짧게 적는다 (예: "착장·데일리룩 소개", "제품 리뷰·구매 링크").
- confidence 는 0~1 사이 숫자 (1에 가까울수록 확실).
"""


# ---------------------------------------------------------------- DB

def resolve_db_path(arg=None):
    """아카이브 DB 경로: --db → .env ARCHIVE_DB → config.json archive_root → archive/archive_index.db"""
    if arg:
        return Path(arg)
    env = os.environ.get("ARCHIVE_DB", "").strip()
    if env:
        p = Path(env)
        return p if p.is_absolute() else PROJECT_ROOT / p
    try:
        cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
        root = Path(cfg.get("archive_root") or "./archive")
        return (root if root.is_absolute() else PROJECT_ROOT / root) / "archive_index.db"
    except Exception:
        return DEFAULT_DB


def connect(db_path):
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _post_columns(conn):
    return {r[1] for r in conn.execute("PRAGMA table_info(posts)")}


def _has_table(conn, name):
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    return row is not None


def _clean_text(text, limit=0):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] if limit else text


def _select_posts(conn, where_sql, params, limit=0):
    cols = _post_columns(conn)
    want = ["id", "title", "url", "platform", "media_name", "category", "keywords", "tags",
            "published_date", "created_at", "summary", "comment"]
    select = ", ".join(f"p.{c}" if c in cols else f"'' AS {c}" for c in want)
    has_bodies = _has_table(conn, "post_bodies")
    body_sql = "b.body" if has_bodies else "''"
    join = "LEFT JOIN post_bodies b ON b.url = p.url" if has_bodies else ""
    sql = (f"SELECT {select}, {body_sql} AS body FROM posts p {join} WHERE {where_sql} "
           "ORDER BY datetime(COALESCE(NULLIF(p.published_date, ''), NULLIF(p.published_date, 'None'), p.created_at)) DESC, p.id DESC")
    args = list(params)
    if limit and limit > 0:
        sql += " LIMIT ?"
        args.append(int(limit))
    return conn.execute(sql, args).fetchall()


def _material(row):
    body = row["body"] or row["summary"] or row["comment"] or ""
    return {
        "id": row["id"],
        "title": _clean_text(row["title"], TITLE_MAX),
        "url": row["url"] or "",
        "platform": row["platform"] or "",
        "media_name": row["media_name"] or "",
        "category": row["category"] or "",
        "keywords": _clean_text(row["keywords"], 160),
        "tags": _clean_text(row["tags"], 160),
        "published_date": (row["published_date"] or row["created_at"] or "")[:10],
        "excerpt": _clean_text(body, BODY_EXCERPT),
    }


def load_examples(conn, limit=MAX_EXAMPLES):
    """사용자가 직접 숨김 처리한 글 — few-shot 예시. 최신 숨김 글부터 limit 개."""
    rows = _select_posts(conn, f"p.is_hidden = 1 AND {TITLE_FILTER}", [], limit)
    return [_material(r) for r in rows]


def list_candidates(conn, limit=0, post_ids=None):
    """아직 숨기지 않은 '비추억 글' 후보 (최신 발행순). 네이버 블로그 글은 조회 단계에서 제외. limit 0/None 이면 전체."""
    where = [TITLE_FILTER, "(p.is_hidden IS NULL OR p.is_hidden = 0)", NAVER_BLOG_EXCLUSION_SQL]
    params = []
    if post_ids:
        ids = [int(i) for i in post_ids]
        where.append(f"p.id IN ({','.join('?' * len(ids))})")
        params += ids
    rows = _select_posts(conn, " AND ".join(where), params, limit or 0)
    return [_material(r) for r in rows]


# ---------------------------------------------------------------- AI 분류

def _format_post(index, p):
    meta = [x for x in (
        p["platform"], p["category"], p["published_date"],
        f"매체 {p['media_name']}" if p["media_name"] else "",
    ) if x]
    lines = [f"[글 {index}] id={p['id']}", f"제목: {p['title']}"]
    if meta:
        lines.append("정보: " + " | ".join(meta))
    if p["keywords"]:
        lines.append(f"키워드: {p['keywords']}")
    if p["tags"]:
        lines.append(f"태그: {p['tags']}")
    if p["excerpt"]:
        lines.append(f"본문 발췌: {p['excerpt']}")
    return "\n".join(lines)


def build_prompt(examples, batch):
    parts = [HIDE_GUIDE]
    if examples:
        blocks = []
        for i, ex in enumerate(examples, 1):
            lines = [f"예시 {i}) 제목: {ex['title']}"]
            meta = [x for x in (ex["platform"], ex["category"], ex["published_date"]) if x]
            if meta:
                lines.append("  정보: " + " | ".join(meta))
            if ex["keywords"]:
                lines.append(f"  키워드: {ex['keywords']}")
            if ex["excerpt"]:
                lines.append(f"  본문 발췌: {ex['excerpt']}")
            blocks.append("\n".join(lines))
        parts.append("\n### 사용자가 직접 숨김 처리한 글 예시 (모두 추억과 무관하다고 판단한 글)\n" + "\n".join(blocks))
    else:
        parts.append("\n### 사용자가 직접 숨김 처리한 글 예시: 아직 없음 — 위 기준만 보고 판단한다.")
    parts.append("\n### 판단할 글들\n" + "\n\n".join(_format_post(i, p) for i, p in enumerate(batch, 1)))
    parts.append(
        "\n### 응답 형식 (JSON 객체 하나만)\n"
        '{"hide": [{"id": 123, "confidence": 0.9, "reason": "착장·코디 소개"}]}\n'
        "숨길 글만 넣고, 숨기지 않을 글은 넣지 않는다. 숨길 글이 없으면 {\"hide\": []} 로 답한다."
    )
    return "\n".join(parts)


def _confidence(value):
    if isinstance(value, bool):
        return 0.5
    if isinstance(value, str):
        value = value.strip().rstrip("%")
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.5
    if num > 1:
        num = num / 100.0 if num <= 100 else 1.0
    return round(max(0.0, min(1.0, num)), 2)


def parse_hide_response(text, valid_ids):
    """모델 응답에서 숨김 후보 [{'id','confidence','reason'}] 만 골라냅니다 (모르는 id·중복 제거)."""
    valid = {int(i) for i in valid_ids}
    parsed = photo_ai._extract_json(text) if text else None
    items = []
    if isinstance(parsed, dict):
        items = parsed.get("hide")
        if items is None:
            items = parsed.get("results") or parsed.get("items") or []
    elif isinstance(parsed, list):
        items = parsed
    out = {}
    if isinstance(items, list):
        for it in items:
            if not isinstance(it, dict):
                continue
            try:
                pid = int(it.get("id"))
            except (TypeError, ValueError):
                continue
            if pid not in valid:
                continue
            conf = _confidence(it.get("confidence", it.get("score")))
            reason = _clean_text(str(it.get("reason") or ""), REASON_MAX)
            if pid not in out or conf > out[pid]["confidence"]:
                out[pid] = {"id": pid, "confidence": conf, "reason": reason}
    if not out and text:   # JSON 이 깨졌어도 {"id": ..., "confidence": ..., "reason": ...} 조각은 건짐
        for m in re.finditer(r'\{[^{}]*"id"\s*:\s*(\d+)[^{}]*\}', text):
            try:
                pid = int(m.group(1))
            except ValueError:
                continue
            if pid not in valid:
                continue
            chunk = m.group(0)
            c = re.search(r'"confidence"\s*:\s*("?[\d.]+%?"?)', chunk)
            r = re.search(r'"reason"\s*:\s*"([^"]*)"', chunk)
            conf = _confidence(c.group(1).strip('"') if c else 0.5)
            reason = _clean_text(r.group(1), REASON_MAX) if r else ""
            out[pid] = {"id": pid, "confidence": conf, "reason": reason}
    return list(out.values())


def find_hide_candidates(conn, cfg=None, *, limit=DEFAULT_CLI_LIMIT, batch_size=DEFAULT_BATCH_SIZE,
                         min_confidence=DEFAULT_MIN_CONFIDENCE, engine="gemini", model=None,
                         examples=None, post_ids=None, progress=None):
    """숨김 아닌 글을 배치로 AI 에 보내 '비추억 글' 후보를 돌려줍니다 (DB 는 바꾸지 않음).

    돌려주는 값: {"engine", "model", "examples", "considered", "scanned", "candidates": [...], "errors": [...]}
    candidates: [{"id", "title", "url", "platform", "media_name", "category", "published_date", "confidence", "reason"}]
    """
    if cfg is None:
        cfg = photo_ai.load_ai_config()
    if examples is None:
        examples = load_examples(conn)
    posts = list_candidates(conn, limit=limit, post_ids=post_ids)
    # 이중 방어: 후보 목록에 네이버 블로그 글이 섞여 있으면 AI 에 보내지 않고 거릅니다.
    posts = [p for p in posts if not is_naver_blog(p.get("platform"), p.get("url"))]
    batch_size = max(1, int(batch_size or DEFAULT_BATCH_SIZE))
    found = {}
    used_models = []
    errors = []
    scanned = 0
    for start in range(0, len(posts), batch_size):
        batch = posts[start:start + batch_size]
        scanned += len(batch)
        prompt = build_prompt(examples, batch)
        text, used = photo_ai.ask_text(cfg, prompt, system=HIDE_SYSTEM_PROMPT, engine=engine, model=model,
                                       feature="post_hide")
        if used and used not in used_models:
            used_models.append(used)
        for hit in parse_hide_response(text, [p["id"] for p in batch]):
            pid = hit["id"]
            if pid not in found or hit["confidence"] > found[pid]["confidence"]:
                found[pid] = hit
        if progress:
            progress(scanned, len(posts))
    by_id = {p["id"]: p for p in posts}
    candidates = []
    for pid, hit in found.items():
        if hit["confidence"] < min_confidence:
            continue
        p = by_id[pid]
        if is_naver_blog(p.get("platform"), p.get("url")):
            continue
        candidates.append({
            "id": pid,
            "title": p["title"],
            "url": p["url"],
            "platform": p["platform"],
            "media_name": p["media_name"],
            "category": p["category"],
            "published_date": p["published_date"],
            "confidence": hit["confidence"],
            "reason": hit["reason"],
        })
    candidates.sort(key=lambda c: c["published_date"], reverse=True)
    candidates.sort(key=lambda c: c["confidence"], reverse=True)
    return {
        "engine": engine,
        "model": ", ".join(used_models) or (model or ""),
        "examples": len(examples),
        "considered": len(posts),
        "scanned": scanned,
        "candidates": candidates,
        "errors": errors,
    }


def set_posts_hidden(conn, ids, hidden=True):
    """posts.is_hidden 을 hidden(기본 True=1)으로 바꾸고 실제로 바뀐 id 목록을 돌려줍니다."""
    ids = [int(i) for i in ids]
    if not ids:
        return []
    found = []
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        found += [r[0] for r in conn.execute(
            f"SELECT id FROM posts WHERE id IN ({','.join('?' * len(chunk))})", chunk)]
    if found:
        for i in range(0, len(found), 400):
            chunk = found[i:i + 400]
            conn.execute(
                f"UPDATE posts SET is_hidden = ? WHERE id IN ({','.join('?' * len(chunk))})",
                [1 if hidden else 0] + chunk)
        conn.commit()
    return found


# ---------------------------------------------------------------- CLI

def _fmt_line(c):
    title = c["title"] or "(제목 없음)"
    line = f"  {c['confidence']:.2f}  id={c['id']:<7} {title}"
    extra = " · ".join(x for x in (c["platform"], c["published_date"], c["category"]) if x)
    lines = [line]
    if c["reason"]:
        lines.append(f"          사유: {c['reason']}")
    if extra:
        lines.append(f"          {extra}")
    if c["url"]:
        lines.append(f"          {c['url']}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", help="아카이브 DB 경로 (기본: archive/archive_index.db)")
    parser.add_argument("--limit", type=int, default=DEFAULT_CLI_LIMIT,
                        help=f"최신 몇 개 글을 살펴볼지 (기본 {DEFAULT_CLI_LIMIT}, 0 = 숨김 아닌 글 전체)")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help=f"AI 에 한 번에 보낼 글 수 (기본 {DEFAULT_BATCH_SIZE})")
    parser.add_argument("--min-confidence", type=float, default=DEFAULT_MIN_CONFIDENCE,
                        help=f"이 신뢰도 이상만 후보로 (기본 {DEFAULT_MIN_CONFIDENCE})")
    parser.add_argument("--engine", choices=["gemini", "local"], default="gemini",
                        help="gemini(기본, GEMINI_API_KEY) 또는 local(LLM Dashboard)")
    parser.add_argument("--model", help="engine=local 일 때 모델 지정")
    parser.add_argument("--ids", help="이 id 들만 살펴보기 (쉼표로 구분)")
    parser.add_argument("--max-show", type=int, default=60, help="화면에 출력할 후보 수 (기본 60)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="후보를 실제로 숨김 처리합니다")
    mode.add_argument("--dry-run", action="store_true", help="후보만 보여 주고 DB 는 그대로 (기본)")
    parser.add_argument("--json", action="store_true", help="결과를 JSON 으로 출력")
    args = parser.parse_args(argv)

    db_path = resolve_db_path(args.db)
    if not db_path.exists():
        print(f"[!] 아카이브 DB 가 없습니다: {db_path}", file=sys.stderr)
        return 1
    post_ids = None
    if args.ids:
        post_ids = [int(x) for x in re.split(r"[,\s]+", args.ids.strip()) if x.isdigit()]
        if not post_ids:
            print("[!] --ids 에 숫자 id 가 없습니다", file=sys.stderr)
            return 1

    conn = connect(db_path)
    try:
        try:
            cfg = photo_ai.load_ai_config()
            result = find_hide_candidates(
                conn, cfg, limit=args.limit, batch_size=args.batch_size,
                min_confidence=args.min_confidence, engine=args.engine, model=args.model,
                post_ids=post_ids,
                progress=(None if args.json else (lambda done, total: print(f"[*] {done:,}/{total:,} 살펴봄...", file=sys.stderr))),
            )
        except photo_ai.LLMError as exc:
            print(f"[!] {exc}", file=sys.stderr)
            return 1

        candidates = result["candidates"]
        if args.apply and candidates:
            hidden_ids = set_posts_hidden(conn, [c["id"] for c in candidates], hidden=True)
            result["hidden"] = len(hidden_ids)
            result["hidden_ids"] = hidden_ids
        elif args.apply:
            result["hidden"] = 0
            result["hidden_ids"] = []

        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        print(f"[*] 숨김 예시 {result['examples']}개 · 살펴본 글 {result['scanned']:,}개"
              f" · 후보 {len(candidates):,}개 (신뢰도 {args.min_confidence:.2f} 이상)"
              + (f" · 모델 {result['model']}" if result["model"] else ""))
        if not result["examples"]:
            print("[i] 직접 숨김 처리한 글이 아직 없어 예시 없이 기준만으로 판별했습니다.")
        for c in candidates[:args.max_show]:
            print(_fmt_line(c))
        if len(candidates) > args.max_show:
            print(f"  ... 그 밖에 {len(candidates) - args.max_show:,}개 (--json 으로 전체 확인)")
        if args.apply:
            print(f"[+] {result.get('hidden', 0)}개 글을 숨김 처리했습니다. "
                  "대시보드 Contents → '🙈 숨김 글 보기'에서 다시 표시할 수 있습니다.")
        else:
            print("[i] 미리보기입니다. DB 는 그대로입니다. 이 후보들을 숨기려면 미리 확인한 뒤 --apply 를 붙여 다시 실행하세요.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
