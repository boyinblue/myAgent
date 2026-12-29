#!/usr/bin/env python3
"""동영상의 말소리를 LLM Dashboard 의 음성 인식 모델(Whisper)로 받아 적어 photos.subtitle 에 저장합니다.

- 저장 형식: 한 줄에 한 마디, "시작 --> 끝 내용".
      00:00:03.200 --> 00:00:05.100 안녕하세요
  말소리가 없는 동영상은 빈 문자열, 아직 인식하지 않은 동영상은 NULL 입니다.
- 주소·토큰은 사진 AI 분석과 같습니다 (config.json 의 photo_ai.base_url, .env 의 LLM_DASHBOARD_TOKEN).
  모델·언어는 config.json 의 photo_stt 로 바꿀 수 있습니다.
- 음성 인식 모델은 LLM Dashboard 관리자가 미리 올려 두어야 합니다 (안 올라가 있으면 시작하지 않음).
- 이미 인식한 동영상은 건너뛰므로 중간에 멈춰도 다시 실행하면 이어서 합니다.
- 원본 매체가 없어도 H.264 변환본(.runtime/video_compat)이 있으면 그것으로 인식합니다.
- config.json 의 photo_ai.skip_sensitive 가 true 면 민감 동영상은 건너뜁니다.

사용법:
    python tools/photo_stt.py run [--limit N] [--redo]   # 아직 인식하지 않은 동영상을 짧은 것부터
    python tools/photo_stt.py one <photo_id>             # 하나만 인식해 결과 출력 (시험용)
    python tools/photo_stt.py stats
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import staff_hold  # noqa: E402  사무실 일시 정지·퇴근
import disk_detach  # noqa: E402  💾 디스크 안전 분리 — drain 중에는 새 음성 인식을 시작하지 않음

LLMError = photo_ai.LLMError
STT_LOCK = pix.PROJECT_ROOT / ".runtime" / "photo_stt.lock"
STT_LOG = pix.PROJECT_ROOT / "logs" / "photo_stt.log"
STT_UNIT = "myagent-photo-stt"
DEFAULTS = {"model": "whisper-large-v3-turbo", "language": "ko"}
RETRY_ERRORS_AFTER_DAYS = 1
STOP_AFTER_CONSECUTIVE_FAILURES = 5
# 말소리가 없는 구간에서 Whisper 가 지어내는 대표적인 문장 (학습에 쓰인 방송·유튜브 자막)
HALLUCINATION_RE = re.compile(
    r"^(시청해 ?주셔서 감사합니다|구독과? ?좋아요.*|다음 (영상|시간)에서? 만나요|.*(자막 제공|자막 by|한글자막).*|MBC 뉴스 .*입니다|이 시각 세계였습니다|한국국토정보공사)[.!~ ]*$")
# 실제로도 하는 말이라, 동영상 전체에서 이 말 하나만 인식됐을 때만 지어낸 것으로 봅니다
LONE_HALLUCINATION_RE = re.compile(r"^감사합니다[.!~ ]*$")


def load_stt_config():
    cfg = photo_ai.load_ai_config()
    with open(pix.CONFIG_PATH, encoding="utf-8") as f:
        stt = dict(DEFAULTS, **(json.load(f).get("photo_stt") or {}))
    return dict(cfg, stt_model=stt["model"], stt_language=stt["language"])


def check_model(cfg):
    """음성 인식 모델이 올라가 있는지 확인합니다. 아니면 LLMError(fatal).
    LLM Dashboard PC 가 잠들어 연결이 안 되면(photo_ai._request) MAC 주소가 설정된 경우
    Wake-on-LAN 패킷을 보내 깨운 뒤에 다시 확인합니다."""
    photo_ai.pick_model(cfg, cfg["stt_model"])


def timestamp(sec):
    ms = max(0, round(float(sec) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def format_subtitle(segments):
    """Whisper 구간 목록 → 저장할 문자열. 빈 구간, 지어낸 문장, 같은 말이 그대로 되풀이되는 구간은 뺍니다."""
    lines, prev = [], None
    for seg in segments:
        text = " ".join(str(seg.get("text") or "").split())
        silent = (seg.get("no_speech_prob") or 0) > 0.6 and (seg.get("avg_logprob") or 0) < -1
        if not text or text == prev or silent or HALLUCINATION_RE.match(text):
            continue
        prev = text
        lines.append(f"{timestamp(seg['start'])} --> {timestamp(seg['end'])} {text}")
    if len(lines) == 1 and LONE_HALLUCINATION_RE.match(prev):
        return ""
    return "\n".join(lines)


def subtitle_to_vtt(subtitle):
    """저장한 문자열 → WebVTT (대시보드 동영상 자막)."""
    cues = []
    for line in (subtitle or "").splitlines():
        m = re.match(r"(\S+ --> \S+) (.+)", line)
        if m:
            text = m[2].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            cues.append(f"{m[1]}\n{text}\n")
    return "WEBVTT\n\n" + "\n".join(cues)


def has_audio(src):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0",
                        str(src)], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise LLMError(f"동영상을 읽지 못했습니다: {r.stderr.strip()[-200:]}")
    return bool(r.stdout.strip())


def transcribe(cfg, src, duration=None, timeout=None):
    """동영상(또는 음성 메모)의 소리만 뽑아(16kHz 모노 FLAC) 모델에 보내고 저장할 문자열을 돌려줍니다. 소리가 없으면 "".
    timeout: 대시보드가 빈칸에서 '텍스트로 변환'을 눌렀을 때처럼 요청을 오래 붙잡지 않도록
             LLM 요청 대기 시간에 상한을 둘 때 씁니다 (기본 상한은 max(300, cfg timeout, 길이×2))."""
    if not has_audio(src):
        return ""
    with tempfile.NamedTemporaryFile(suffix=".flac") as audio:
        r = subprocess.run(["nice", "-n", "10", "ffmpeg", "-v", "error", "-y", "-i", str(src), "-map", "0:a:0", "-vn",
                            "-ac", "1", "-ar", "16000", audio.name], capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise LLMError(f"소리를 뽑지 못했습니다: {r.stderr.strip()[-200:]}")
        wait = max(300, cfg["timeout"], int(duration or 0) * 2)
        if timeout:
            wait = max(30, min(wait, int(timeout)))
        req_cfg = dict(cfg, timeout=wait)
        resp = photo_ai._request(req_cfg, "POST", "/audio/transcriptions",
                                 files={"file": ("audio.flac", audio.read(), "audio/flac")},
                                 data={"model": cfg["stt_model"], "language": cfg["stt_language"],
                                       "response_format": "verbose_json"})
    segments = resp.get("segments") if isinstance(resp, dict) else None
    if not isinstance(segments, list):
        raise LLMError(f"응답에 시각 정보(segments)가 없습니다: {str(resp)[:200]}", fatal=True)
    return format_subtitle(segments)


def save(conn, sha256, model, subtitle=None, error=None):
    # 무거운 ffmpeg·Whisper 호출이 끝난 뒤의 짧은 쓰기만 짧은 BEGIN IMMEDIATE 트랜잭션으로 기록합니다.
    def write():
        conn.execute("UPDATE photos SET subtitle = COALESCE(?, subtitle), subtitle_model = ?, subtitle_error = ?, subtitle_at = ? "
                     "WHERE sha256 = ?", (subtitle, model, error and error[:500], pix.now_iso(), sha256))
        conn.commit()
    pix.with_db_retry(conn, write, immediate=True)


def todo(conn, cfg, redo=False):
    """인식할 동영상 (짧은 것부터). 실패한 것은 하루가 지나면 다시 시도합니다."""
    where = ["p.media_type = 'video'", "p.error IS NULL",
             "EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)"]
    if not redo:
        where.append("p.subtitle IS NULL")
        where.append(f"(p.subtitle_error IS NULL OR datetime(p.subtitle_at) < datetime('now', '-{RETRY_ERRORS_AFTER_DAYS} day'))")
    if cfg["skip_sensitive"]:
        where.append("NOT EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 AND fl.sensitive = 1)")
    return conn.execute(f"SELECT p.id, p.sha256, p.duration FROM photos p WHERE {' AND '.join(where)} "
                        "ORDER BY p.duration, p.id").fetchall()


def _source(conn, roots, row):
    src = pix._find_source(conn, roots, row["id"])
    if src is None and pix.compat_path(row["sha256"]).is_file():
        src = pix.compat_path(row["sha256"])
    return src


def process(conn, cfg, row, src):
    try:
        subtitle = transcribe(cfg, src, row["duration"])
    except subprocess.TimeoutExpired as exc:
        save(conn, row["sha256"], cfg["stt_model"], error=f"시간 초과: {exc.cmd[0]}")
        raise LLMError("소리를 뽑는 시간이 너무 오래 걸립니다")
    except LLMError as exc:
        if not exc.fatal:   # 서버·설정 문제는 동영상 탓이 아니니 기록하지 않음 (다음에 다시 시도)
            save(conn, row["sha256"], cfg["stt_model"], error=str(exc))
        raise
    save(conn, row["sha256"], cfg["stt_model"], subtitle=subtitle)
    return subtitle


def _process_with_reconnect(conn, cfg, row, src):
    """LLM Dashboard 연결이 끊기면 1분 간격으로 30분까지 기다렸다 같은 동영상을 다시 인식합니다.
    응답이 너무 늦는 것(ReadTimeout)은 그 동영상의 실패로 기록하고 넘어갑니다."""
    for attempt in range(photo_ai.RECONNECT_TRIES + 1):
        try:
            return process(conn, cfg, row, src)
        except LLMError as exc:
            if "ReadTimeout" in str(exc):
                save(conn, row["sha256"], cfg["stt_model"], error="음성 인식 응답이 너무 늦습니다")
                raise LLMError("음성 인식 응답이 너무 늦습니다")
            if not exc.retry or attempt == photo_ai.RECONNECT_TRIES:
                raise
            if attempt == 0:
                print(f"[!] {exc} — {photo_ai.RECONNECT_WAIT}초마다 다시 시도합니다", flush=True)
            time.sleep(photo_ai.RECONNECT_WAIT)
    raise AssertionError("unreachable")


def start_background():
    """음성 인식을 백그라운드로 띄웁니다. 반환: "systemd" | "process" | None(이미 실행 중)"""
    return pix.run_background(STT_UNIT, STT_LOG, [sys.executable, "-u", str(Path(__file__).resolve()), "run"])


def cmd_run(conn, cfg, pcfg, args):
    """목록을 다 인식하면 그사이 포터 등으로 새로 들어온 동영상이 있는지 다시 보고, 있으면 이어서 합니다."""
    if staff_hold.held("scribe") or disk_detach.active():   # PC 를 깨우기 전에 확인합니다
        print("[i] Scribe 가 쉬는 중이거나 디스크 분리 준비 중이라 인식하지 않습니다", flush=True)
        return
    check_model(cfg)
    tried = set()
    while True:
        rows = [r for r in todo(conn, cfg, args.redo) if r["id"] not in tried]
        if args.limit:
            rows = rows[:args.limit]
        if not rows and tried:
            return
        tried.update(r["id"] for r in rows)
        if not _run_rows(conn, cfg, pcfg, args, rows):
            return
        if args.limit or not rows:
            return


def _run_rows(conn, cfg, pcfg, args, rows):
    """rows 를 차례로 인식합니다. 중간에 멈추면 False."""
    print(f"[*] 모델 {cfg['stt_model']} 로 동영상 {len(rows)}개 음성 인식 (합계 {sum(r['duration'] or 0 for r in rows) / 60:.0f}분 분량)",
          flush=True)
    roots = pix._connected_roots(pcfg)
    done = spoken = failed = no_source = streak = 0
    finished = True
    t0 = time.time()
    for n, row in enumerate(rows, 1):
        if staff_hold.held("scribe") or disk_detach.active():
            print("[i] 디스크 분리 준비 중이거나 쉬게 해서 멈춥니다. 남은 동영상은 다음에 이어서 합니다", flush=True)
            finished = False
            break
        src = _source(conn, roots, row)
        if src is None:
            no_source += 1
            continue
        try:
            spoken += bool(_process_with_reconnect(conn, cfg, row, src))
            done += 1
            streak = 0
        except LLMError as exc:
            if exc.fatal:
                print(f"[!] 중단: {exc}", flush=True)
                finished = False
                break
            failed += 1
            streak += 1
            print(f"[!] {row['id']} ({src.name}): {exc}", flush=True)
            if streak >= STOP_AFTER_CONSECUTIVE_FAILURES:
                print(f"[!] {streak}개 연속 실패해 중단합니다.", flush=True)
                finished = False
                break
        if n % 10 == 0:
            print(f"[*] {n}/{len(rows)} 완료 {done} (말소리 있음 {spoken}), 실패 {failed}, 매체 없음 {no_source}", flush=True)
    print(f"[+] 음성 인식 끝 ({time.time() - t0:.0f}초): 완료 {done} (말소리 있음 {spoken}), 실패 {failed}, 매체 없음 {no_source}")
    return finished


def cmd_one(conn, cfg, pcfg, photo_id):
    check_model(cfg)
    row = conn.execute("SELECT id, sha256, duration FROM photos WHERE id = ? AND media_type = 'video'", (photo_id,)).fetchone()
    src = row and _source(conn, pix._connected_roots(pcfg), row)
    if not src:
        print("[!] 동영상이 아니거나 연결된 매체에서 원본을 찾지 못했습니다.")
        return 1
    t0 = time.time()
    subtitle = process(conn, cfg, row, src)
    print(f"파일: {src}\n길이 {row['duration'] or 0:.0f}초, 인식 {time.time() - t0:.1f}초\n{subtitle or '(말소리 없음)'}")
    return 0


def cmd_stats(conn):
    total, done, spoken, err = conn.execute(
        """SELECT COUNT(*), SUM(subtitle IS NOT NULL), SUM(COALESCE(subtitle, '') != ''), SUM(subtitle IS NULL AND subtitle_error IS NOT NULL)
           FROM photos p WHERE media_type = 'video' AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)""").fetchone()
    print(f"음성 인식 {done or 0:,} / {total:,}개, 말소리 있음 {spoken or 0:,}, 실패 {err or 0:,}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="아직 인식하지 않은 동영상을 인식")
    p_run.add_argument("--limit", type=int, default=0)
    p_run.add_argument("--redo", action="store_true", help="이미 인식한 동영상도 다시")
    p_one = sub.add_parser("one", help="동영상 하나 인식 (시험용)")
    p_one.add_argument("photo_id", type=int)
    sub.add_parser("stats")
    args = parser.parse_args()

    cfg = load_stt_config()
    pcfg = pix.load_config()
    lock = None
    if args.cmd == "run":
        lock = pix._acquire_lock(STT_LOCK, "stt")
        if lock is None:
            print(f"[i] 음성 인식이 이미 실행 중이라 건너뜁니다 ({STT_LOCK})")
            return 0
        print(f"[*] {datetime.now().isoformat(timespec='seconds')} 음성 인식 시작", flush=True)
    conn = pix.connect(pcfg["db_path"])
    conn.execute("PRAGMA busy_timeout = 60000")
    try:
        if args.cmd == "run":
            cmd_run(conn, cfg, pcfg, args)
        elif args.cmd == "one":
            return cmd_one(conn, cfg, pcfg, args.photo_id)
        else:
            cmd_stats(conn)
    except LLMError as exc:
        print(f"[!] {exc}")
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
