#!/usr/bin/env python3
"""사진 디스크(Data, 첫 번째 사진 매체)를 Backup 디스크로 매일 복사합니다 (rsync).

원본·대상은 config.json 의 photo_index.media[0] 과 photo_index.backup 입니다. 둘 다 path 와 fs_uuid 가 맞는
디스크로 마운트되어 있을 때만 실행하므로, 디스크가 빠져 있어도 빈 폴더를 원본으로 삼거나 SD카드 루트에 쓰지 않습니다.

원본에서 지우거나 바꾼 파일은 바로 없애지 않고 Backup 디스크의 .backup_deleted/<시각>/ 에 30일 보관합니다.
2차 백업까지 성공하면 이 보관분을 여유가 많은 2차 디스크로 넘겨 Backup 디스크의 공간을 비웁니다.
원본에서 폴더 이름을 바꾸거나 파일을 옮긴 것은 지우고 다시 복사하지 않고, 대상에서도 위치만 바꿉니다.
한 번에 너무 많이 지워지거나 공간이 모자라면 아무것도 바꾸지 않고 멈춥니다.

photo_index.backup2 (MyPassport)가 있으면 위 백업이 성공한 뒤 Backup 디스크를 그 디스크의 myAgent_backup/ 폴더로
한 번 더 복사합니다 (백업의 백업). 그 폴더 밖의 파일은 건드리지 않습니다.

사용법:
    python tools/disk_backup.py --dry-run   # 무엇이 바뀌는지만 확인
    python tools/disk_backup.py             # 지금 백업
    python tools/disk_backup.py --force     # 지워진 파일이 많아도 백업
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import disks  # noqa: E402
import disk_detach  # noqa: E402  💾 디스크 안전 분리 — drain 중에는 새 백업을 시작하지 않음
import staff_hold  # noqa: E402  ☁️ Cloud 일시 정지·퇴근 — 쉬는 중이면 새 백업을 시작하지 않음

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / ".runtime" / "disk_backup.lock"
STATUS = ROOT / ".runtime" / "disk_backup_status.json"   # 사무실의 Cloud 가 보여 주는 마지막 결과
LOG = ROOT / "logs" / "disk_backup.log"
DELETED_DIR = ".backup_deleted"
SECOND_DIR = "myAgent_backup"   # 2차 백업 디스크에서 이 폴더만 씁니다
KEEP_DAYS = 30
MAX_DELETE = 2000              # 한 번에 이보다 많이 지워지면 실수로 보고 멈춤
RESERVE = 1024 ** 3            # 복사 뒤에도 남겨 둘 공간
STAMP_FORMAT = "%Y%m%d-%H%M%S"
EXCLUDES = ["/lost+found/", f"/{DELETED_DIR}/", "/Pictures/.incoming/", "/iPhone/.incoming/"]   # .incoming: 받는 중인 조각


class BackupError(Exception):
    """detail: 파일 이름이 들어갈 수 있어 로그와 텔레그램에만 적고 화면에는 보내지 않는 내용"""

    def __init__(self, message, detail=""):
        super().__init__(message)
        self.detail = detail


def say(text):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}", flush=True)


def read_status():
    try:
        data = json.loads(STATUS.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(**fields):
    """결과를 남깁니다. 실패해도 마지막으로 성공한 시각(last_ok)은 이어 적습니다."""
    old = read_status()
    data = {"last_ok": old.get("last_ok"), **({"second": old["second"]} if "second" in old else {}), **fields}
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS.with_name(f"{STATUS.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATUS)


def write_second(**fields):
    """2차 백업 결과를 STATUS 의 second 에 남깁니다. 1차 결과는 그대로 둡니다."""
    data = read_status()
    old = data.get("second") if isinstance(data.get("second"), dict) else {}
    write_status(**{**data, "second": {"last_ok": old.get("last_ok"), **fields}})


def now_text():
    return datetime.now().astimezone().isoformat(timespec="seconds")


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


def load_second():
    """2차 백업의 (원본, 대상 폴더). 설정하지 않았으면 None. 꺼져 있는 디스크는 켭니다."""
    src, dst = disks.load_backup_config(), disks.load_backup2_config()
    if not dst["path"]:
        return None
    if not src["fs_uuid"] or not dst["fs_uuid"]:
        raise BackupError("2차 백업에는 Backup 과 backup2 의 fs_uuid 가 모두 필요합니다")
    if src["fs_uuid"] == dst["fs_uuid"]:
        raise BackupError("Backup 과 2차 백업이 같은 디스크입니다")
    if disks.state(src)[0] != "on":
        raise BackupError(f"Backup 디스크({src['path']})가 연결되어 있지 않습니다")
    state = disks.state(dst)[0]
    if state != "on" and not (state == "standby" and disks.wake(dst)):
        raise BackupError(f"2차 백업 디스크 {dst['label']}({dst['path']})가 연결되어 있지 않습니다")
    return Path(src["path"]), Path(dst["path"], SECOND_DIR)


def _exclude_pattern(rel):
    """rsync --exclude 용 패턴. 경로에 든 *, ?, [ 는 와일드카드가 아니라 글자 그대로로 만듭니다."""
    return re.sub(r"([\\*?\[])", r"\\\1", rel) if re.search(r"[*?\[]", rel) else rel


def external_symlinks(src):
    """원본 안의 심볼릭 링크 중 매체 밖(예: MyPassport 아카이브)을 가리키는 것들의 상대 경로.

    rsync -a 는 링크를 따라가지 않고 링크 자체를 복사하므로, 그대로 두면 백업 디스크의 실제 사본이
    링크로 덮어써지고(기존 사본은 .backup_deleted 로 밀려 30일 뒤 삭제됩니다). 이 경로들을 --exclude 하면
    rsync 가 링크를 건너뛰고, 제외된 대상은 --delete 대상에서도 빠져 기존 실사본이 그대로 남습니다."""
    root = Path(src).resolve()
    found = []
    for base, dirs, files in os.walk(root):
        for name in [*dirs, *files]:
            path = Path(base, name)
            if not path.is_symlink():
                continue
            try:
                target = path.resolve(strict=False)
            except (OSError, ValueError):
                continue
            if target == root or root in target.parents:
                continue   # 매체 안을 가리키는 링크는 그대로 백업합니다
            rel = "/" + path.relative_to(root).as_posix()
            found.append(rel + "/" if name in dirs else rel)
    return sorted(set(found))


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
        raise BackupError(f"rsync 실패 (코드 {r.returncode})", " / ".join(lines[:3]))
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


def find_moves(src, dst, plan):
    """원본에서 위치만 바뀐 파일의 (대상의 지금 위치, 새 위치) 목록.
    지워질 파일과 새로 복사할 파일 중 이름·크기·수정 시각이 모두 같고, 그런 짝이 하나뿐인 것만 고릅니다."""
    def index(root, names):
        found = {}
        for rel in names:
            path = Path(root, rel)
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                st = path.stat()
            except OSError:
                continue
            found.setdefault((path.name, st.st_size, int(st.st_mtime)), []).append(rel)
        return found

    old = index(dst, plan["deleted"])
    new = index(src, plan["copied"]) if old else {}
    return [(old[key][0], rels[0]) for key, rels in new.items() if len(rels) == 1 and len(old.get(key, ())) == 1]


def apply_moves(dst, moves):
    """대상 안에서 이름만 바꿉니다. 새 위치에 이미 뭔가 있거나 옮기지 못하면 그대로 두고 rsync 에 맡깁니다."""
    moved = 0
    for old, new in moves:
        target = dst / new
        try:
            if os.path.lexists(target):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(dst / old, target)
            moved += 1
        except OSError:
            continue
    return moved


def offload_deleted(src, dst):
    """1차 디스크의 삭제 보관분을 2차 디스크의 같은 보관함으로 옮깁니다. 넘기지 못한 파일은 1차에 그대로 남습니다.
    2차에도 같은 파일이 보관돼 있으면 하드 링크로 이어 붙여 공간을 더 쓰지 않습니다. 보관 기간은 2차에서 이어집니다."""
    def stamps(root):
        folder = root / DELETED_DIR
        return sorted(p for p in (folder.iterdir() if folder.is_dir() else [])
                      if re.fullmatch(r"\d{8}-\d{6}", p.name) and p.is_dir() and not p.is_symlink())

    for path in stamps(src):
        size = sum(f.lstat().st_size for f in path.rglob("*") if not f.is_dir())
        if shutil.disk_usage(dst).free < size + RESERVE:
            say(f"[!] 2차 디스크 공간이 모자라 삭제 보관분을 옮기지 않았습니다: {path.name}")
            return
        target = dst / DELETED_DIR / path.name
        links = [f"--link-dest={p}" for p in stamps(dst) if p != target][-5:]
        target.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["rsync", "-a", "--remove-source-files", *links, f"{path}/", f"{target}/"],
                           capture_output=True, text=True, errors="replace")
        if r.returncode:
            say(f"[!] 삭제 보관분을 다 옮기지 못했습니다 (rsync 코드 {r.returncode}): {path.name}")
            return
        for base, _, _ in os.walk(path, topdown=False):
            try:
                os.rmdir(base)   # 비어 있을 때만 지워짐
            except OSError:
                pass
        say(f"[+] 삭제 보관분을 2차 디스크로 옮김: {path.name} ({size / 1e6:,.1f}MB)")


def backup(src, dst, dry_run=False, force=False, now=None):
    now = now or datetime.now()
    skipped = unreadable_dirs(src)
    for rel in skipped:
        say(f"[!] 권한이 없어 백업하지 못하는 폴더: {rel}")
    linked = external_symlinks(src)
    if linked:
        say(f"[*] 매체 밖을 가리키는 심볼릭 링크 {len(linked):,}개는 백업에서 건너뜁니다 (기존 백업 사본 유지)")
    excludes = EXCLUDES + [_exclude_pattern(rel) for rel in skipped + linked]

    plan = rsync(src, dst, excludes, "--dry-run")
    moves = find_moves(src, dst, plan)
    if moves and dry_run:
        say(f"[*] {dst}: 이 중 위치만 바뀐 {len(moves):,}개는 복사하지 않고 옮깁니다")
    elif moves:
        say(f"[*] {dst}: 위치만 바뀐 {apply_moves(dst, moves):,}개를 새 위치로 옮김")
        plan = rsync(src, dst, excludes, "--dry-run")
    removed = [x for x in plan["deleted"] if not x.endswith("/")]   # 빈 폴더는 세지 않음
    say(f"[*] {src} → {dst}: 복사 {len(plan['copied']):,}개 ({plan['bytes'] / 1e6:,.1f}MB), 삭제 반영 {len(removed):,}개")
    if dry_run:
        return plan
    if len(removed) > MAX_DELETE and not force:
        raise BackupError(f"지워질 파일이 {len(removed):,}개로 너무 많아 멈췄습니다. "
                          "맞다면 tools/disk_backup.py --force 로 실행하세요")
    if shutil.disk_usage(dst).free < plan["bytes"] + RESERVE:
        raise BackupError(f"백업 디스크({dst}) 공간이 모자랍니다 (필요 {plan['bytes'] / 1e9:.1f}GB + 여유 1GB)")

    done = rsync(src, dst, excludes, "--backup", f"--backup-dir={dst / DELETED_DIR / now.strftime(STAMP_FORMAT)}")
    prune(dst, now)
    say(f"[+] 완료: 복사 {len(done['copied']):,}개, 삭제 반영 {len(done['deleted']):,}개, "
        f"남은 공간 {shutil.disk_usage(dst).free / 1e9:.1f}GB")
    return done


def run(force=False):
    """백업하고 결과를 STATUS 에 남깁니다. 성공하면 2차 백업도 합니다."""
    if disk_detach.active():
        say("[i] 디스크 분리 준비 중이라 백업을 건너뜁니다")
        return
    if staff_hold.held("cloud"):
        say("[i] Cloud 일시 정지 중이라 백업을 건너뜁니다")
        return
    started = now_text()
    write_status(state="running", started_at=started)
    try:
        src, dst = load_disks()
        done = backup(src, dst, force=force)
        finished = now_text()
        write_status(state="done", started_at=started, finished_at=finished, last_ok=finished, bytes=done["bytes"],
                     copied=len(done["copied"]), deleted=len(done["deleted"]), free=shutil.disk_usage(dst).free)
    except BaseException as exc:
        message = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
        write_status(state="failed", started_at=started, finished_at=now_text(), message=message)
        raise
    run_second(force)


def run_second(force=False):
    """Backup 디스크 → 2차 백업 디스크. 설정하지 않았으면 아무것도 하지 않습니다."""
    if not disks.load_backup2_config()["path"]:
        return
    if disk_detach.active():
        say("[i] 디스크 분리 준비 중이라 2차 백업을 건너뜁니다")
        return
    if staff_hold.held("cloud"):
        say("[i] Cloud 일시 정지 중이라 2차 백업을 건너뜁니다")
        return
    started = now_text()
    write_second(state="running", started_at=started)
    try:
        src, dst = load_second()
        dst.mkdir(exist_ok=True)
        done = backup(src, dst, force=force)
        offload_deleted(src, dst)
        finished = now_text()
        write_second(state="done", started_at=started, finished_at=finished, last_ok=finished, bytes=done["bytes"],
                     copied=len(done["copied"]), deleted=len(done["deleted"]), free=shutil.disk_usage(dst).free)
    except BaseException as exc:
        message = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
        write_second(state="failed", started_at=started, finished_at=now_text(), message=message)
        if isinstance(exc, BackupError):
            raise BackupError(f"2차 백업: {exc}", exc.detail) from exc
        raise


def notify_failure(message):
    import html
    text = f"⚠️ <b>사진 디스크 백업 실패</b>\n{html.escape(message[:500])}"
    sys.path.insert(0, str(ROOT / "content-crawler"))
    try:
        from utils.secrets import load_environment
        from utils.telegram_notifier import TelegramNotifier
        load_environment()   # systemd 타이머로 실행하면 .env 가 아직 읽히지 않은 상태
        TelegramNotifier().send_message(text)
    except Exception as exc:
        say(f"[!] 텔레그램 알림 실패: {type(exc).__name__}")
    try:
        from utils.kakao_notifier import KakaoNotifier
        KakaoNotifier().send_message(text)   # 설정이 없으면 아무 일도 하지 않음
    except Exception as exc:
        say(f"[!] 카카오톡 알림 실패: {type(exc).__name__}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="아무것도 바꾸지 않고 확인만")
    parser.add_argument("--force", action="store_true", help="지워진 파일이 많아도 백업")
    parser.add_argument("--auto", action="store_true", help="자동 실행용: 실패하면 텔레그램(설정 시 카카오톡도)으로 알림")
    args = parser.parse_args()
    try:
        if disk_detach.active():
            say("[i] 디스크 분리 준비 중이라 백업을 건너뜁니다")
            return 0
        if staff_hold.held("cloud"):
            say("[i] Cloud 일시 정지 중이라 백업을 건너뜁니다")
            return 0
        import fcntl
        LOCK.parent.mkdir(parents=True, exist_ok=True)
        with open(LOCK, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                say("[i] 이미 백업 중이라 건너뜁니다")
                return 0
            if args.dry_run:
                backup(*load_disks(), dry_run=True)
                second = load_second()
                if second:
                    backup(*second, dry_run=True)
            else:
                run(args.force)
    except (BackupError, disks.DiskConfigError, OSError) as exc:
        message = ": ".join(filter(None, (str(exc), getattr(exc, "detail", ""))))
        say(f"[!] {message}")
        if args.auto:
            notify_failure(message)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
