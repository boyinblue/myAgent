#!/usr/bin/env python3
"""사진 디스크(Data, 첫 번째 사진 매체)를 Backup 디스크로 매일 복사합니다 (rsync).

원본·대상은 config.json 의 photo_index.media[0] 과 photo_index.backup 입니다. 둘 다 path 와 fs_uuid 가 맞는
디스크로 마운트되어 있을 때만 실행하므로, 디스크가 빠져 있어도 빈 폴더를 원본으로 삼거나 SD카드 루트에 쓰지 않습니다.

원본에서 지우거나 바꾼 파일은 바로 없애지 않고 Backup 디스크의 .backup_deleted/<시각>/ 에 30일 보관합니다.
한 번에 너무 많이 지워지거나 공간이 모자라면 아무것도 바꾸지 않고 멈춥니다.

사용법:
    python tools/disk_backup.py --dry-run   # 무엇이 바뀌는지만 확인
    python tools/disk_backup.py             # 지금 백업
    python tools/disk_backup.py --force     # 지워진 파일이 많아도 백업
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import disks  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / ".runtime" / "disk_backup.lock"
DELETED_DIR = ".backup_deleted"
KEEP_DAYS = 30
MAX_DELETE = 2000              # 한 번에 이보다 많이 지워지면 실수로 보고 멈춤
RESERVE = 1024 ** 3            # 복사 뒤에도 남겨 둘 공간
STAMP_FORMAT = "%Y%m%d-%H%M%S"
EXCLUDES = ["/lost+found/", f"/{DELETED_DIR}/", "/iPhone/.incoming/"]   # .incoming: 받는 중인 조각


class BackupError(Exception):
    pass


def say(text):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}", flush=True)


def load_disks():
    cfg = disks._read_config_file(disks.CONFIG_PATH).get(disks.SECTION) or {}
    media = cfg.get("media") or []
    if not media:
        raise BackupError("config.json 에 사진 매체(photo_index.media)가 없습니다")
    src, dst = media[0], disks.load_backup_config()
    for name, m in (("Data", src), ("Backup", dst)):
        if not m.get("path") or not m.get("fs_uuid"):
            raise BackupError(f"{name} 디스크의 path 와 fs_uuid 를 config.json 에 모두 적어 주세요")
        if disks.state(m)[0] != "on":
            raise BackupError(f"{name} 디스크({m['path']})가 연결되어 있지 않습니다")
    if src["fs_uuid"] == dst["fs_uuid"]:
        raise BackupError("Data 와 Backup 이 같은 디스크입니다")
    return Path(src["path"]), Path(dst["path"])


def unreadable_dirs(src):
    """권한이 없어 읽지 못하는 폴더. 그대로 두면 rsync 가 오류로 보고 삭제 반영을 통째로 건너뜁니다."""
    found = []
    for base, dirs, _ in os.walk(src):
        for name in list(dirs):
            path = Path(base, name)
            if not path.is_symlink() and not os.access(path, os.R_OK | os.X_OK):
                dirs.remove(name)
                rel = f"/{path.relative_to(src)}/"
                if rel not in EXCLUDES:
                    found.append(rel)
    return found


def rsync(src, dst, excludes, *extra):
    cmd = ["rsync", "-a", "--delete-after", "--itemize-changes", "--stats",
           *(f"--exclude={e}" for e in excludes), *extra, f"{src}/", f"{dst}/"]
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", env={**os.environ, "LC_ALL": "C.UTF-8"})
    if r.returncode not in (0, 24):   # 24: 복사하는 사이 원본에서 사라진 파일이 있음 (다음 백업에서 반영)
        lines = r.stderr.strip().splitlines()
        raise BackupError(f"rsync 실패 (코드 {r.returncode}): " + " / ".join(lines[:3]))
    lines = r.stdout.splitlines()
    size = re.search(r"^Total transferred file size: ([\d,]+)", r.stdout, re.M)
    if not size:
        raise BackupError("rsync 결과를 읽지 못했습니다")
    return {"copied": [x[12:] for x in lines if x.startswith(">f")],
            "deleted": [x[12:] for x in lines if x.startswith("*deleting")],
            "bytes": int(size[1].replace(",", ""))}


def prune(dst, now):
    folder = dst / DELETED_DIR
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        try:
            made = datetime.strptime(path.name, STAMP_FORMAT)
        except ValueError:
            continue
        if path.is_dir() and not path.is_symlink() and now - made > timedelta(days=KEEP_DAYS):
            shutil.rmtree(path)
            say(f"[-] 보관 기간({KEEP_DAYS}일)이 지난 삭제분 정리: {path.name}")


def backup(src, dst, dry_run=False, force=False, now=None):
    now = now or datetime.now()
    skipped = unreadable_dirs(src)
    for rel in skipped:
        say(f"[!] 권한이 없어 백업하지 못하는 폴더: {rel}")
    excludes = EXCLUDES + [re.sub(r"([\\*?\[])", r"\\\1", rel) if re.search(r"[*?\[]", rel) else rel for rel in skipped]

    plan = rsync(src, dst, excludes, "--dry-run")
    say(f"[*] {src} → {dst}: 복사 {len(plan['copied']):,}개 ({plan['bytes'] / 1e6:,.1f}MB), 삭제 반영 {len(plan['deleted']):,}개")
    if dry_run:
        return plan
    if len(plan["deleted"]) > MAX_DELETE and not force:
        raise BackupError(f"지워질 항목이 {len(plan['deleted']):,}개로 너무 많아 멈췄습니다. "
                          "맞다면 tools/disk_backup.py --force 로 실행하세요")
    if shutil.disk_usage(dst).free < plan["bytes"] + RESERVE:
        raise BackupError(f"Backup 디스크 공간이 모자랍니다 (필요 {plan['bytes'] / 1e9:.1f}GB + 여유 1GB)")

    done = rsync(src, dst, excludes, "--backup", f"--backup-dir={dst / DELETED_DIR / now.strftime(STAMP_FORMAT)}")
    prune(dst, now)
    say(f"[+] 완료: 복사 {len(done['copied']):,}개, 삭제 반영 {len(done['deleted']):,}개, "
        f"남은 공간 {shutil.disk_usage(dst).free / 1e9:.1f}GB")
    return done


def notify_failure(message):
    try:
        import html
        sys.path.insert(0, str(ROOT / "content-crawler"))
        from utils.telegram_notifier import TelegramNotifier
        TelegramNotifier().send_message(f"⚠️ <b>사진 디스크 백업 실패</b>\n{html.escape(message[:500])}")
    except Exception as exc:
        say(f"[!] 텔레그램 알림 실패: {type(exc).__name__}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="아무것도 바꾸지 않고 확인만")
    parser.add_argument("--force", action="store_true", help="지워진 파일이 많아도 백업")
    parser.add_argument("--auto", action="store_true", help="자동 실행용: 실패하면 텔레그램으로 알림")
    args = parser.parse_args()
    try:
        import fcntl
        LOCK.parent.mkdir(parents=True, exist_ok=True)
        with open(LOCK, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                say("[i] 이미 백업 중이라 건너뜁니다")
                return 0
            backup(*load_disks(), dry_run=args.dry_run, force=args.force)
    except (BackupError, disks.DiskConfigError, OSError) as exc:
        say(f"[!] {exc}")
        if args.auto:
            notify_failure(str(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
