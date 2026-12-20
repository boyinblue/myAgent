#!/usr/bin/env python3
"""숫자로만 된 사진 파일 이름 앞에 촬영 날짜·시각을 붙입니다.

    1468767441112.jpeg  →  20160717_181722_1468767441112.jpeg   (촬영일시 2016-07-17 18:17:22)

대상: 이름(확장자 뺀 부분)이 숫자로만 되어 있고, 사진에 촬영일시(EXIF)가 있는 파일.
이미 YYYYMMDD 로 시작하는 숫자 이름(예: 20211217134737894)은 건너뜁니다.
원래 숫자는 지우지 않고 뒤에 남겨, 다른 곳에 있는 같은 이름과 짝을 찾을 수 있게 합니다.

    python tools/photo_rename_dates.py              # 미리보기 (아무것도 바꾸지 않음)
    python tools/photo_rename_dates.py --apply      # 실제로 이름 바꾸기 (기록은 logs/photo_rename_dates_*.tsv)
    python tools/photo_rename_dates.py undo logs/photo_rename_dates_20261215-040000.tsv   # 되돌리기
"""

import argparse
import csv
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import photo_index as pix  # noqa: E402

DIGITS = re.compile(r"^\d+$")
DATE_FIRST = re.compile(r"^(19|20)\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])")
LOG_DIR = pix.PROJECT_ROOT / "logs"


def _taken(taken_at):
    try:
        return datetime.strptime((taken_at or "")[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def candidates(conn):
    """[(file_id, media, rel_path, new_name)] 와 건너뛴 수 {사유: 수}."""
    rows = conn.execute(
        """SELECT f.id, m.name AS media, f.rel_path, p.taken_at FROM photo_files f
           JOIN photos p ON p.id = f.photo_id JOIN media m ON m.id = f.media_id
           WHERE f.missing = 0 ORDER BY f.rel_path""").fetchall()
    out, skipped = [], {}
    for r in rows:
        name = r["rel_path"].rsplit("/", 1)[-1]
        stem, dot, ext = name.rpartition(".")
        if not dot:
            stem, ext = name, ""
        if not DIGITS.match(stem):
            continue
        if DATE_FIRST.match(stem) and len(stem) >= 14:
            skipped["이미 날짜로 시작"] = skipped.get("이미 날짜로 시작", 0) + 1
            continue
        dt = _taken(r["taken_at"])
        if dt is None:
            skipped["촬영일시 없음"] = skipped.get("촬영일시 없음", 0) + 1
            continue
        out.append((r["id"], r["media"], r["rel_path"], f"{dt:%Y%m%d_%H%M%S}_{name}"))
    return out, skipped


def cmd_plan(conn, apply):
    cfg = pix.load_config()
    todo, skipped = candidates(conn)
    for _, media, rel, new in todo[:15]:
        print(f"  {media}:{rel}\n    → {new}")
    if len(todo) > 15:
        print(f"  ... 외 {len(todo) - 15}개")
    print(f"[*] 바꿀 파일 {len(todo)}개" + "".join(f", {k} {v}개 건너뜀" for k, v in skipped.items()))
    if not apply:
        print("[i] 미리보기입니다. 실제로 바꾸려면 --apply")
        return 0
    lock = pix.acquire_scan_lock("rename-dates")
    if lock is None:
        print("[!] 사진 스캔이 실행 중입니다. 끝난 뒤 다시 실행하세요.")
        return 1
    LOG_DIR.mkdir(exist_ok=True)
    log_path = LOG_DIR / f"photo_rename_dates_{datetime.now():%Y%m%d-%H%M%S}.tsv"
    done = failed = 0
    with open(log_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["file_id", "media", "old_rel_path", "new_rel_path"])
        for fid, media, rel, new in todo:
            try:
                new_rel = pix.rename_file(conn, cfg, fid, new)
            except (ValueError, OSError) as exc:
                failed += 1
                print(f"[!] {media}:{rel}: {exc}")
                continue
            w.writerow([fid, media, rel, new_rel])
            fh.flush()
            done += 1
    print(f"[+] {done}개 바꿈, 실패 {failed}개. 되돌리기: python tools/photo_rename_dates.py undo {log_path.relative_to(pix.PROJECT_ROOT)}")
    return 0 if not failed else 1


def cmd_undo(conn, log_file):
    cfg = pix.load_config()
    lock = pix.acquire_scan_lock("rename-dates-undo")
    if lock is None:
        print("[!] 사진 스캔이 실행 중입니다. 끝난 뒤 다시 실행하세요.")
        return 1
    with open(log_file, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    done = failed = 0
    for r in reversed(rows):
        cur = conn.execute("SELECT rel_path FROM photo_files WHERE id = ? AND missing = 0", (int(r["file_id"]),)).fetchone()
        if cur is None or cur["rel_path"] != r["new_rel_path"]:
            failed += 1
            print(f"[!] {r['new_rel_path']}: 그 뒤로 옮겨졌거나 없어져 건너뜀")
            continue
        try:
            pix.rename_file(conn, cfg, int(r["file_id"]), r["old_rel_path"].rsplit("/", 1)[-1])
            done += 1
        except (ValueError, OSError) as exc:
            failed += 1
            print(f"[!] {r['new_rel_path']}: {exc}")
    print(f"[+] {done}개 되돌림, 실패 {failed}개")
    return 0 if not failed else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="실제로 이름 바꾸기 (없으면 미리보기)")
    sub = parser.add_subparsers(dest="cmd")
    p_undo = sub.add_parser("undo", help="--apply 기록 파일로 되돌리기")
    p_undo.add_argument("log_file")
    args = parser.parse_args()
    conn = pix.connect(pix.load_config()["db_path"])
    conn.execute("PRAGMA busy_timeout = 60000")
    try:
        if args.cmd == "undo":
            return cmd_undo(conn, args.log_file)
        return cmd_plan(conn, args.apply)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
