#!/usr/bin/env python3
"""같은 내용(SHA-256) 사진이 한 매체에 여러 개 있을 때, 남길 파일을 규칙 점수 + Gemini 판단으로 고르고 정리합니다.

남길 파일을 고르는 기준 (점수가 높을수록 남김):
  - 파일명의 날짜·시각이 촬영일과 같으면 가산점 (20161012_003401.jpg ↔ 2016-10-12 00:34:01)
  - 폴더 이름이 구체적일수록 가산점 ("161011_1차집회" > "2304" > "SD카드#1", "Download")
  - 폴더 이름의 날짜가 촬영일과 가까우면, AI 설명·키워드와 겹치는 말이 폴더 이름에 있으면 가산점
  - 사본 같은 이름("(1)", "복사본"), 임시·다운로드 폴더는 감점
Gemini(GEMINI_API_KEY)에는 파일 경로·촬영일·AI 설명·규칙 점수만 보냅니다 (사진 자체는 보내지 않음).
Gemini 를 못 쓰면 규칙 점수만으로 고릅니다.

결정은 사진 DB photo_dedupe 에 남고, 대시보드 '같은 사진' 화면에서 남길 파일로 미리 골라져 보입니다.

사용법:
  photo_dedupe.py plan [--redo] [--limit N] [--no-llm]   남길 파일 결정 (파일은 옮기지 않음)
  photo_dedupe.py show                                     결정 목록
  photo_dedupe.py apply [--yes]                            결정대로 나머지를 정리함(.photo_trash)으로 옮김
                                                           (대시보드 정리함에서 되돌릴 수 있음)
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gemini_status  # noqa: E402
import gemini_usage  # noqa: E402
import photo_index as pix  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS photo_dedupe (sha256 TEXT NOT NULL, media_id INTEGER NOT NULL, keep_rel_path TEXT NOT NULL,
    candidates TEXT, reason TEXT, model TEXT, decided_at TEXT, PRIMARY KEY (sha256, media_id));
"""
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
BATCH = 15   # Gemini 한 번에 판단할 묶음 수

# 무엇을 찍었는지 말해 주지 않는 폴더 이름
_GENERIC_DIR = re.compile(
    r"^(dcim|camera|100andro|\d{3}[a-z_]{0,8}|pictures?|photos?|images?|사진|screenshots?|스크린샷|download(s)?|다운로드|"
    r"kakaotalk|카카오톡|temp|tmp|backup|백업|새\s*폴더(\s*\(\d+\))?|new folder|misc|기타|etc|sd\s*카드\s*#?\d*|sdcard\d*|"
    r"dcim\d*|저장된?\s*사진|all|모음|정리|미분류)$", re.IGNORECASE)
_DATE_ONLY_DIR = re.compile(r"^(\d{2,4}\s*년도?|\d{4}|\d{6}|\d{8}|\d{2,4}[-_.]\d{1,2}([-_.]\d{1,2})?)$")
_WORD = re.compile(r"[가-힣]{2,}|[A-Za-z]{3,}")
_NAME_DT = [   # 파일명 안의 날짜·시각
    (re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-_.]?(\d{2})[-_.]?(\d{2})[-_ T]?(\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})(?!\d)"), True),
    (re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-_.]?(\d{2})[-_.]?(\d{2})(?!\d)"), False),
]
_EPOCH_MS = re.compile(r"(?<!\d)(1[2-7]\d{11})(?!\d)")
_YEAR_DIR = re.compile(r"^(\d{2}|\d{4})\s*년도?$|^((?:19|20)\d{2})$")
_DIR_DATE = re.compile(r"(?<!\d)(\d{2}|\d{4})(\d{2})(\d{2})?(?!\d)")


class DedupeError(Exception):
    pass


def ensure_tables(conn):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "photo_dedupe" not in tables:
        pix.with_db_retry(conn, lambda: conn.executescript(SCHEMA))


# ---------------------------------------------------------------- 규칙 점수

def _parse_taken(taken):
    if not taken:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(taken[:19] if "T" in fmt or " " in fmt else taken[:10], fmt)
        except ValueError:
            continue
    return None


def _name_date(stem):
    """파일명에서 (datetime, 시각까지 있는지). 못 찾으면 (None, False)."""
    for rx, has_time in _NAME_DT:
        m = rx.search(stem)
        if m:
            try:
                parts = [int(x) for x in m.groups()]
                return datetime(*parts), has_time
            except ValueError:
                continue
    m = _EPOCH_MS.search(stem)
    if m:
        try:
            return datetime.fromtimestamp(int(m.group(1)) / 1000), True
        except (ValueError, OSError):
            pass
    return None, False


def _dir_date(name):
    """'161011_1차집회', '2304', '20190906' 같은 폴더 이름의 날짜 (일이 없으면 1일)."""
    m = _DIR_DATE.search(name)
    if not m:
        return None
    y, mo, d = m.group(1), int(m.group(2)), int(m.group(3) or 1)
    y = int(y) + (2000 if len(y) == 2 else 0)
    try:
        return datetime(y, mo, d)
    except ValueError:
        return None


def score_file(rel_path, taken, words):
    """남길 만한 정도 (높을수록 좋음)와 그 근거. words: AI 설명·키워드에서 뽑은 말."""
    parts = rel_path.split("/")
    dirs, name = parts[:-1], parts[-1]
    stem = os.path.splitext(name)[0]
    notes, score = [], 0.0
    taken_dt = _parse_taken(taken)

    nd, has_time = _name_date(stem)
    ref = taken_dt or nd   # 촬영일이 없으면 파일명 날짜로 폴더 날짜를 비교합니다
    if nd and taken_dt:
        if has_time and abs((nd - taken_dt).total_seconds()) <= 120:
            score += 3
            notes.append("파일명 날짜·시각 = 촬영일시")
        elif nd.date() == taken_dt.date():
            score += 2
            notes.append("파일명 날짜 = 촬영일")
        else:
            score -= 0.5
            notes.append("파일명 날짜 ≠ 촬영일")

    spec = 0.0
    for d in dirs:
        dn = d.strip()
        if not dn or _GENERIC_DIR.match(dn):
            continue
        if _DATE_ONLY_DIR.match(dn):
            spec += 0.5
            ym = _YEAR_DIR.match(dn)
            if ym and ref:
                yv = ym.group(1) or ym.group(2)
                y = int(yv) + (2000 if len(yv) == 2 else 0)
                score += 0.5 if y == ref.year else -0.5
                notes.append(f"연도 폴더 {'=' if y == ref.year else '≠'} {'촬영' if taken_dt else '파일명'} 연도 ({dn})")
                continue
        else:
            spec += 1.0 + (0.5 if _WORD.search(dn) and re.search(r"\d", dn) else 0)
        dd = _dir_date(dn)
        if dd and ref:
            gap = abs((dd.date() - ref.date()).days)
            what = "촬영일" if taken_dt else "파일명 날짜"
            if gap == 0:
                score += 1
                notes.append(f"폴더 날짜 = {what} ({dn})")
            elif gap <= 3:
                score += 0.5
                notes.append(f"폴더 날짜 ≈ {what} ({dn})")
    if spec:
        notes.append(f"폴더 구체성 {spec:g}")
    score += spec

    path_text = "/".join(dirs).lower()
    hits = sorted({w for w in words if len(w) >= 2 and w.lower() in path_text})
    if hits:
        score += min(len(hits), 3) * 0.7
        notes.append("설명과 겹치는 폴더 말: " + ", ".join(hits[:3]))

    if pix._JUNK_NAME.search(stem):
        score -= 2
        notes.append("사본 같은 이름")
    if pix._JUNK_DIR.search("/".join(dirs)):
        score -= 1.5
        notes.append("임시·다운로드 폴더")
    return round(score, 2), notes


# ---------------------------------------------------------------- 묶음 모으기

def collect_groups(conn, redo=False, limit=None):
    """한 매체 안에 같은 내용 파일이 2개 이상인 묶음 목록."""
    ensure_tables(conn)
    rows = conn.execute(
        """SELECT p.id AS photo_id, p.sha256, p.taken_at, f.id AS file_id, f.media_id, f.rel_path, f.modified_at, m.name AS media
           FROM photos p JOIN photo_files f ON f.photo_id = p.id AND f.missing = 0 JOIN media m ON m.id = f.media_id
           WHERE (p.id, f.media_id) IN (SELECT photo_id, media_id FROM photo_files WHERE missing = 0
                                        GROUP BY photo_id, media_id HAVING COUNT(*) > 1)
           ORDER BY p.id, f.media_id, f.rel_path""").fetchall()
    groups = {}
    for r in rows:
        groups.setdefault((r["sha256"], r["media_id"]), []).append(r)
    done = set() if redo else {(r[0], r[1]) for r in conn.execute("SELECT sha256, media_id FROM photo_dedupe")}
    out = []
    for (sha, media_id), files in groups.items():
        if (sha, media_id) in done and any(f["rel_path"] == _decided_path(conn, sha, media_id) for f in files):
            continue
        ai = conn.execute("SELECT caption FROM photo_ai WHERE sha256 = ?", (sha,)).fetchone()
        tags = [t[0] for t in conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ?", (sha,))]
        caption = ai["caption"] if ai and ai["caption"] else ""
        words = set(tags) | set(_WORD.findall(caption))
        cands = []
        for f in files:
            s, notes = score_file(f["rel_path"], f["taken_at"], words)
            cands.append({"file_id": f["file_id"], "rel_path": f["rel_path"], "score": s, "notes": notes,
                          "rank": pix.keeper_rank(f)})
        cands.sort(key=lambda c: (-c["score"], c["rank"]))
        out.append({"sha256": sha, "media_id": media_id, "media": files[0]["media"], "photo_id": files[0]["photo_id"],
                    "taken_at": files[0]["taken_at"], "caption": caption, "tags": tags, "candidates": cands})
        if limit and len(out) >= limit:
            break
    return out


def _decided_path(conn, sha, media_id):
    r = conn.execute("SELECT keep_rel_path FROM photo_dedupe WHERE sha256 = ? AND media_id = ?", (sha, media_id)).fetchone()
    return r[0] if r else None


# ---------------------------------------------------------------- Gemini

def gemini_models():
    with open(pix.CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    own = (cfg.get("photo_dedupe") or {}).get("models")
    models = own or ((cfg.get("autopilot") or {}).get("models") or {}).get("gemini") or ["gemini-flash-lite-latest"]
    return [models] if isinstance(models, str) else list(models)


def _gemini(prompt, models, ref=""):
    import requests
    try:
        from shared_credentials import load_shared_environment
        load_shared_environment()
    except Exception:
        pass
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise DedupeError(".env 에 GEMINI_API_KEY 가 없습니다")
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}}
    last = None
    for model in models:
        for attempt in range(3):
            started = time.monotonic()
            try:
                resp = requests.post(GEMINI_URL.format(model=model), headers={"x-goog-api-key": key}, json=body, timeout=120)
            except requests.RequestException as exc:
                gemini_usage.record_gemini_usage("photo_dedupe", model, "error",
                                                 latency_ms=int((time.monotonic() - started) * 1000),
                                                 ref=ref, error=type(exc).__name__)
                last = f"{model}: {type(exc).__name__}"
                time.sleep(2 ** attempt)
                continue
            latency_ms = int((time.monotonic() - started) * 1000)
            gemini_status.record(model, resp)
            try:
                payload = resp.json()
            except ValueError:
                payload = {}
            usage = payload.get("usageMetadata") if isinstance(payload, dict) else None
            if resp.status_code in (401, 403) or (resp.status_code == 400 and "API_KEY_INVALID" in (resp.text or "")):
                gemini_usage.record_gemini_usage("photo_dedupe", model, "auth_error", latency_ms=latency_ms,
                                                 ref=ref, error=f"HTTP {resp.status_code}")
                raise DedupeError(f"Gemini 인증 실패 ({resp.status_code}). GEMINI_API_KEY 를 확인하세요")
            if resp.status_code == 429:
                gemini_usage.record_gemini_usage("photo_dedupe", model, "rate_limit", latency_ms=latency_ms,
                                                 ref=ref, error="HTTP 429")
                last = f"{model}: HTTP 429"
                time.sleep(2 ** attempt * 2)
                continue
            if resp.status_code in (500, 502, 503, 504):
                gemini_usage.record_gemini_usage("photo_dedupe", model, "error", latency_ms=latency_ms,
                                                 ref=ref, error=f"HTTP {resp.status_code}")
                last = f"{model}: HTTP {resp.status_code}"
                time.sleep(2 ** attempt * 2)
                continue
            if resp.status_code != 200:   # 모델 이름이 없거나 바뀜 → 다음 모델
                gemini_usage.record_gemini_usage("photo_dedupe", model, "error", latency_ms=latency_ms,
                                                 ref=ref, error=f"HTTP {resp.status_code}")
                last = f"{model}: HTTP {resp.status_code} {resp.text[:120]}"
                break
            parts = ((payload.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts)
            try:
                result = json.loads(text)
            except ValueError:
                gemini_usage.record_gemini_usage("photo_dedupe", model, "error", usage_metadata=usage,
                                                 latency_ms=latency_ms, ref=ref, error="JSON 이 아닌 응답")
                last = f"{model}: JSON 이 아닌 응답"
                break
            gemini_usage.record_gemini_usage("photo_dedupe", model, "ok", usage_metadata=usage,
                                             latency_ms=latency_ms, ref=ref)
            return result, model
    raise DedupeError(f"Gemini 요청 실패 ({last})")


PROMPT = """너는 사진 보관함 정리를 돕는다. 아래 묶음마다 같은 사진(내용이 완전히 같은 파일)이 여러 경로에 있다.
묶음마다 남길 파일 하나를 골라라. 나머지는 정리함으로 옮겨진다.

고르는 기준 (위가 더 중요):
1. 폴더·디렉터리 이름이 더 구체적인 쪽: 무슨 일·장소·행사인지 알 수 있는 이름("161011_1차집회", "제주 가족여행")이
   날짜만 있는 이름("2304", "16년도")보다, 날짜만 있는 이름이 "SD카드#1", "Camera", "Download", "새 폴더"보다 낫다.
   파일명 자체가 내용을 설명하는 이름("477GB인식.jpg", "첫돌_케이크.jpg")도 구체적인 쪽으로 본다.
2. 사진 설명(AI 설명·키워드)과 폴더 이름이 잘 맞는 쪽.
3. 파일명의 날짜·시각이 촬영일과 같은 쪽 (원래 카메라가 붙인 이름일 가능성이 큼).
4. "(1)", "복사본" 같은 사본 이름, 다운로드·임시·백업 폴더는 피한다.
score 는 위 기준으로 계산한 참고 점수이고 notes 는 그 근거다. 점수가 비슷하거나 이름의 뜻을 따져 봐야 하면 네가 판단해라.

JSON 으로만 답해라: {{"decisions": [{{"group": 묶음번호, "keep": 후보번호, "reason": "한국어 한 문장"}}]}}

{groups}"""


def ask_gemini(groups, models):
    payload = []
    for gi, g in enumerate(groups):
        payload.append({"group": gi, "taken_at": g["taken_at"], "caption": g["caption"][:200], "tags": g["tags"][:8],
                        "candidates": [{"no": ci, "path": c["rel_path"], "score": c["score"], "notes": c["notes"]}
                                       for ci, c in enumerate(g["candidates"])]})
    data, model = _gemini(PROMPT.format(groups=json.dumps(payload, ensure_ascii=False, indent=1)), models,
                          ref=f"groups:{len(groups)}")
    out = {}
    for d in (data or {}).get("decisions") or []:
        try:
            gi, ci = int(d["group"]), int(d["keep"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= gi < len(groups) and 0 <= ci < len(groups[gi]["candidates"]):
            out[gi] = (ci, str(d.get("reason") or "")[:300])
    return out, model


# ---------------------------------------------------------------- 명령

def plan(conn, redo=False, limit=None, use_llm=True, verbose=True):
    groups = collect_groups(conn, redo, limit)
    if not groups:
        print("[i] 새로 판단할 중복 묶음이 없습니다")
        return 0
    models = gemini_models() if use_llm else []
    now = datetime.now().isoformat(timespec="seconds")
    for start in range(0, len(groups), BATCH):
        chunk = groups[start:start + BATCH]
        picks, model = {}, "rule"
        if use_llm:
            try:
                picks, model = ask_gemini(chunk, models)
            except DedupeError as exc:
                print(f"[!] {exc} — 이 묶음들은 규칙 점수로 고릅니다", flush=True)
        for gi, g in enumerate(chunk):
            if gi in picks:
                ci, reason = picks[gi]
                used = model
            else:
                ci, reason, used = 0, "규칙 점수가 가장 높음: " + (", ".join(g["candidates"][0]["notes"]) or "차이 없음 — 짧은 경로"), "rule"
            keep = g["candidates"][ci]
            conn.execute(
                """INSERT INTO photo_dedupe (sha256, media_id, keep_rel_path, candidates, reason, model, decided_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(sha256, media_id) DO UPDATE SET
                   keep_rel_path = excluded.keep_rel_path, candidates = excluded.candidates, reason = excluded.reason,
                   model = excluded.model, decided_at = excluded.decided_at""",
                (g["sha256"], g["media_id"], keep["rel_path"],
                 json.dumps([{k: c[k] for k in ("rel_path", "score", "notes")} for c in g["candidates"]], ensure_ascii=False),
                 reason, used, now))
            if verbose:
                print(f"\n[{g['photo_id']}] 촬영 {g['taken_at'] or '-'} · {g['caption'][:50]}")
                for c in g["candidates"]:
                    mark = "● 남김" if c is keep else "  정리"
                    print(f"  {mark} {c['score']:>5}  {g['media']}:{c['rel_path']}")
                print(f"     ↳ ({used}) {reason}")
        conn.commit()
    print(f"\n[+] {len(groups)}개 묶음의 남길 파일을 정했습니다. 파일은 아직 옮기지 않았습니다 (`photo_dedupe.py apply`).")
    return len(groups)


def decisions(conn):
    """{(sha256, media_id): {keep_rel_path, reason, model}}"""
    ensure_tables(conn)
    return {(r["sha256"], r["media_id"]): dict(r) for r in conn.execute("SELECT * FROM photo_dedupe")}


def keepers_for(conn, sha256, frows):
    """대시보드용: 이 사진의 파일들(frows: id, media_id, rel_path) 중 결정된 남길 파일 {media_id: (file_id, reason, model)}."""
    ensure_tables(conn)
    out = {}
    for r in conn.execute("SELECT media_id, keep_rel_path, reason, model FROM photo_dedupe WHERE sha256 = ?", (sha256,)):
        f = next((f for f in frows if f["media_id"] == r["media_id"] and f["rel_path"] == r["keep_rel_path"]), None)
        if f is not None:
            out[r["media_id"]] = (f["id"], r["reason"], r["model"])
    return out


def apply(conn, cfg, yes=False):
    ensure_tables(conn)
    remove, kept, plans = [], {}, []
    for (sha, media_id), d in decisions(conn).items():
        files = conn.execute(
            """SELECT f.id, f.photo_id, f.rel_path FROM photo_files f JOIN photos p ON p.id = f.photo_id
               WHERE p.sha256 = ? AND f.media_id = ? AND f.missing = 0""", (sha, media_id)).fetchall()
        keep = next((f for f in files if f["rel_path"] == d["keep_rel_path"]), None)
        if keep is None or len(files) < 2:   # 남길 파일이 사라졌거나 이미 정리됨
            continue
        drop = [f for f in files if f["id"] != keep["id"]]
        remove += [f["id"] for f in drop]
        kept[keep["photo_id"]] = (keep["photo_id"], keep["rel_path"])
        plans.append((keep["rel_path"], [f["rel_path"] for f in drop]))
    if not remove:
        print("[i] 옮길 파일이 없습니다 (먼저 `photo_dedupe.py plan`)")
        return 0
    for k, drops in plans:
        print(f"● {k}")
        for p in drops:
            print(f"   → 정리함: {p}")
    if not yes:
        ans = input(f"\n{len(remove)}개 파일을 정리함으로 옮길까요? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            print("[i] 취소했습니다")
            return 0
    batch = pix.new_batch("duplicate-ai")
    res = pix.trash_files(conn, cfg, remove, "duplicate", batch, kept)
    print(f"[+] {res['moved']}개를 정리함으로 옮겼습니다 (묶음 {batch}). 건너뜀 {len(res['skipped'])}개")
    for p, why in res["skipped"][:20]:
        print(f"    - {p}: {why}")
    return res["moved"]


def main():
    ap = argparse.ArgumentParser(description="중복 사진 남길 파일 고르기 (규칙 + Gemini) · 정리")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--redo", action="store_true", help="이미 정한 묶음도 다시 판단")
    p.add_argument("--limit", type=int)
    p.add_argument("--no-llm", action="store_true", help="Gemini 없이 규칙 점수만")
    sub.add_parser("show")
    a = sub.add_parser("apply")
    a.add_argument("--yes", action="store_true", help="묻지 않고 옮김")
    args = ap.parse_args()

    cfg = pix.load_config()
    conn = pix.connect(cfg["db_path"])
    try:
        if args.cmd == "plan":
            plan(conn, args.redo, args.limit, not args.no_llm)
        elif args.cmd == "show":
            for (sha, mid), d in decisions(conn).items():
                print(f"{d['model']:<26} {d['keep_rel_path']}\n{'':<26} ↳ {d['reason']}")
        elif args.cmd == "apply":
            lock = pix.acquire_scan_lock("dedupe")
            if lock is None:
                print("[!] 사진 스캔이 실행 중입니다. 끝난 뒤 다시 실행하세요.")
                return 1
            try:
                apply(conn, cfg, args.yes)
            finally:
                lock.close()
    except DedupeError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
