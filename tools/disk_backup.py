#!/usr/bin/env python3
"""사진 디스크(data1)를 Backup 디스크(backup1)로 매일 복사하고(rsync), MyPassport 에는 data1 과
data2/Pictures 를 함께 백업하며(data2 것은 data1 의 Pictures 와 섞이지 않게 data2/Pictures 폴더에 둠.
동영상 심볼릭 링크는 허용 폴더 안의 유효한 파일만 따라가 실제 파일로 복사), data2 전체를 backup2 SD카드로 1:1 미러합니다.

원본·대상은 config.json photo_index 의 media[0]·backup·backup2·videos·backup_sd 이며 path 와 fs_uuid 가 맞는
디스크로 마운트되어 있을 때만 실행합니다 (빈 폴더를 원본으로 삼거나 SD카드 루트에 쓰지 않음).

원본에서 지우거나 바꾼 파일은 바로 없애지 않고 대상 디스크의 .backup_deleted/<시각>[-data1|-data2|-backup2]/ 에
30일 보관합니다. 2차(MyPassport) 백업이 성공하면 backup1 의 삭제 보관분을 MyPassport 로 넘겨 backup1 공간을 비웁니다.
원본에서 폴더 이름을 바꾸거나 파일을 옮긴 것은 지우고 다시 복사하지 않고, 대상에서도 위치만 바꿉니다.
한 번에 너무 많이 지워지거나 공간이 모자라면 아무것도 바꾸지 않고 멈춥니다.

1차(data1→backup1) · 2차(data1+data2/Pictures→MyPassport) · backup2 미러(data2→backup2)는 서로 독립적으로 상태를 기록합니다.
1차가 실패해도 2차·미러는 따로 시도합니다.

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
import stat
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
RESERVE = 5 * 1024 ** 3        # 복사 뒤에도 남겨 둘 공간 (최소 5 GiB)
STAMP_FORMAT = "%Y%m%d-%H%M%S"
STAMP_RE = re.compile(r"^(\d{8}-\d{6})(?:-([A-Za-z0-9_]+))?$")
EXCLUDES = ["/lost+found/", f"/{DELETED_DIR}/", "/Pictures/.incoming/", "/iPhone/.incoming/"]   # .incoming: 받는 중인 조각
PICTURES_DIR = "Pictures"           # data2 원본 쪽: data2/Pictures/<YY년도>/<YYYYMM>/
SECOND_DATA2_DIR = "data2"          # MyPassport/myAgent_backup/data2/Pictures — data1 의 Pictures 와 서로 지우지 않게 나눔
OLD_PICTURES_DIR = "키즈노트"        # 2027-01-01 이전에 data2/Pictures 를 백업하던 폴더 이름 (있으면 새 위치로 옮김)
PICTURES_SUBDIRS = ("20년도", "21년도", "22년도", "23년도", "24년도", "25년도", "26년도")
PICTURES_MIN_FILES = 25_000
PICTURES_MIN_BYTES = 50_000_000_000
VIDEOS_DIR = "Videos"
VIDEOS_MIN_FILES = 60             # 빈 마운트를 거르는 값. 동영상을 몇 개 지워도 멈추지 않게 실제(2027-01-01: 72개 · 84.6GB)보다 낮게 둠
VIDEOS_MIN_BYTES = 60_000_000_000
BACKUP_SD_EXCLUDES = ["/lost+found/", f"/{DELETED_DIR}/", "/Pictures/.incoming/", "/받은파일/.incoming/"]
STATUS_SECTIONS = ("second", "backup_sd")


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
    """결과를 남깁니다. 실패해도 마지막으로 성공한 시각(last_ok)과 다른 단계의 기록은 이어 적습니다."""
    old = read_status()
    data = {"last_ok": old.get("last_ok"),
            **{k: old[k] for k in STATUS_SECTIONS if k in old}, **fields}
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS.with_name(f"{STATUS.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATUS)


def write_section(section, **fields):
    """1차 결과는 그대로 두고 단계별 결과(second·backup_sd)를 STATUS 에 남깁니다."""
    data = read_status()
    old = data.get(section) if isinstance(data.get(section), dict) else {}
    write_status(**{**data, section: {"last_ok": old.get("last_ok"), **fields}})


def write_second(**fields):
    write_section("second", **fields)


def write_backup_sd(**fields):
    write_section("backup_sd", **fields)


def now_text():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _free_space(path):
    """대상 폴더가 아직 없으면 있는 상위 폴더의 여유 공간을 봅니다."""
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free


def _photo_index_cfg():
    return disks._read_config_file(disks.CONFIG_PATH).get(disks.SECTION) or {}


def load_disks():
    cfg = _photo_index_cfg()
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


def _linked_roots(data2):
    """data1 의 심볼릭 링크를 따라가도 되는 허용 폴더 — config 의 linked_roots 중 data2 안에 있는 것.
    설정이 없으면 data2/Videos 만 허용합니다."""
    cfg = _photo_index_cfg()
    base = Path(data2).resolve()
    roots = []
    for raw in cfg.get("linked_roots") or []:
        try:
            path = Path(str(raw)).resolve()
        except (OSError, ValueError):
            continue
        if path == base or base in path.parents:
            roots.append(path)
    if not roots:
        default = base / VIDEOS_DIR
        if default.is_dir():
            roots.append(default)
    return roots


def load_second():
    """2차(MyPassport) 통합 백업에 필요한 원본·대상. 설정하지 않았으면 None. 꺼져 있는 2차 디스크는 켭니다.
    data1(+허용 링크 추적) + data2/Pictures → MyPassport/myAgent_backup/."""
    cfg = _photo_index_cfg()
    media = cfg.get("media") or []
    if not media:
        raise BackupError("config.json 에 사진 매체(photo_index.media)가 없습니다")
    data1, videos, dst_cfg = media[0], disks.load_videos_config(), disks.load_backup2_config()
    if not dst_cfg["path"]:
        return None
    for name, m in (("Data", data1), ("Videos(data2)", videos)):
        if not m.get("path") or not m.get("fs_uuid"):
            raise BackupError(f"{name} 디스크의 path 와 fs_uuid 를 config.json 에 모두 적어 주세요")
        if disks.state(m)[0] != "on":
            raise BackupError(f"{name} 디스크({m['path']})가 연결되어 있지 않습니다")
    if not dst_cfg.get("fs_uuid"):
        raise BackupError("2차 백업에는 MyPassport 의 fs_uuid 가 필요합니다")
    if dst_cfg["fs_uuid"] in (data1["fs_uuid"], videos["fs_uuid"]):
        raise BackupError("2차 백업 대상이 원본과 같은 디스크입니다")
    state = disks.state(dst_cfg)[0]
    if state != "on" and not (state == "standby" and disks.wake(dst_cfg)):
        raise BackupError(f"2차 백업 디스크 {dst_cfg['label']}({dst_cfg['path']})가 연결되어 있지 않습니다")
    backup1 = disks.load_backup_config()
    data2 = Path(videos["path"])
    return {"data1": Path(data1["path"]), "data2": data2, "pictures2": data2 / PICTURES_DIR,
            "dst": Path(dst_cfg["path"], SECOND_DIR),
            "backup1": Path(backup1["path"]) if backup1.get("path") else None,
            "allowed_roots": _linked_roots(data2)}


def load_backup_sd():
    """data2 → backup2 1:1 미러의 (원본, 대상). 설정하지 않았으면 None."""
    src, dst = disks.load_videos_config(), disks.load_backup_sd_config()
    if not dst["path"]:
        return None
    for name, m in (("Videos(data2)", src), ("backup2", dst)):
        if not m.get("path") or not m.get("fs_uuid"):
            raise BackupError(f"{name} 디스크의 path 와 fs_uuid 를 config.json 에 모두 적어 주세요")
        if disks.state(m)[0] != "on":
            raise BackupError(f"{name} 디스크({m['path']})가 연결되어 있지 않습니다")
    if src["fs_uuid"] == dst["fs_uuid"]:
        raise BackupError("data2 와 backup2 가 같은 디스크입니다")
    return Path(src["path"]), Path(dst["path"])


def _tree_stats(path):
    """(일반 파일 수, 바이트 합) — 심볼릭 링크는 세지 않습니다."""
    files = size = 0
    for base, _, names in os.walk(path):
        for name in names:
            try:
                st = os.lstat(os.path.join(base, name))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                files += 1
                size += st.st_size
    return files, size


def require_tree(path, label, min_files, min_bytes, subdirs=()):
    """빈 마운트·덜 채워진 원본으로 --delete 하지 않도록 최소 파일 수·바이트를 확인합니다."""
    path = Path(path)
    if not path.is_dir():
        raise BackupError(f"{label} 원본 폴더가 없습니다: {path}")
    missing = [d for d in subdirs if not (path / d).is_dir()]
    if missing:
        raise BackupError(f"{label} 원본 폴더가 준비되지 않았습니다: {', '.join(missing)} 없음")
    files, size = _tree_stats(path)
    if files < min_files or size < min_bytes:
        raise BackupError(f"{label} 원본이 준비되지 않았습니다 (파일 {files:,}개 / {size / 1e9:.1f}GB — "
                          f"최소 {min_files:,}개 / {min_bytes / 1e9:.0f}GB)")
    return files, size


def require_pictures2(path):
    return require_tree(path, "data2/Pictures", PICTURES_MIN_FILES, PICTURES_MIN_BYTES, PICTURES_SUBDIRS)


def second_pictures2_dir(dst, dry_run=False):
    """MyPassport 에서 data2/Pictures 를 두는 폴더. 예전 이름(키즈노트)으로 남은 사본은 다시 복사하지 않고 이름만 바꿉니다.
    dry_run 이면 바꾸지 않고 지금 사본이 있는 폴더를 돌려줍니다."""
    new, old = Path(dst, SECOND_DATA2_DIR, PICTURES_DIR), Path(dst, OLD_PICTURES_DIR)
    if os.path.lexists(new) or not old.is_dir():
        return new
    if dry_run:
        return old
    new.parent.mkdir(parents=True, exist_ok=True)
    os.rename(old, new)
    say(f"[*] {old} 를 {new} 로 옮김")
    return new


def _second_data1_excludes(dst):
    """data1 을 2차로 복사할 때 건드리지 않을 폴더: data2 사본 (예전 이름으로 남아 있으면 그것도)."""
    return [f"/{d}/" for d in (SECOND_DATA2_DIR, OLD_PICTURES_DIR)
            if d == SECOND_DATA2_DIR or Path(dst, d).is_dir()]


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


def classify_symlinks(src, allowed_roots=()):
    """rsync -L(copy-links)로 따라가도 되는 심볼릭 링크와 건너뛸 링크를 나눕니다.

    따라가는 링크: 허용 루트(예: /mnt/data2/Videos) 안 — 실존하는 일반 파일을 가리키는 파일 심링크이고,
    같은 대상을 가리키는 링크가 하나뿐일 때. 깨진 링크·허용 밖·디렉터리 심링크(루프)·중복 대상은 건너뜁니다.
    반환: (따라갈 링크 상대경로들, 건너뛸 링크 상대경로들)"""
    root = Path(src).resolve()
    allowed = [Path(r).resolve() for r in allowed_roots]
    follow, blocked, seen = [], [], set()
    for base, dirs, files in os.walk(root):
        for name in [*dirs, *files]:
            path = Path(base, name)
            if not path.is_symlink():
                continue
            is_dir_link = name in dirs
            rel = "/" + path.relative_to(root).as_posix() + ("/" if is_dir_link else "")
            try:
                target = path.resolve(strict=True)
            except (OSError, RuntimeError, ValueError):   # 깨진 링크·루프
                blocked.append(rel)
                continue
            inside_allowed = any(target == r or r in target.parents for r in allowed)
            if is_dir_link or not target.is_file() or not inside_allowed or target in seen:
                blocked.append(rel)
                continue
            seen.add(target)
            follow.append(rel)
    return sorted(follow), sorted(blocked)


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


def rsync(src, dst, excludes, *extra, copy_links=False):
    cmd = ["rsync", "-a", *(["-L"] if copy_links else []), "--mkpath", "--delete-after", "--itemize-changes", "--stats",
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


def _stamp_time(name):
    m = STAMP_RE.match(str(name))
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), STAMP_FORMAT)
    except ValueError:
        return None


def prune_folder(folder, now):
    folder = Path(folder)
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        made = _stamp_time(path.name)
        if made is None:
            continue
        if path.is_dir() and not path.is_symlink() and now - made > timedelta(days=KEEP_DAYS):
            shutil.rmtree(path)
            say(f"[-] 보관 기간({KEEP_DAYS}일)이 지난 삭제분 정리: {path.name}")


def prune(dst, now):
    prune_folder(Path(dst) / DELETED_DIR, now)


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
                      if STAMP_RE.match(p.name) and p.is_dir() and not p.is_symlink())

    for path in stamps(src):
        size = sum(f.lstat().st_size for f in path.rglob("*") if not f.is_dir())
        if _free_space(dst) < size + RESERVE:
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


def backup(src, dst, dry_run=False, force=False, now=None, copy_links=False, allowed_link_roots=(),
           extra_excludes=(), base_excludes=None, stamp_suffix="", deleted_root=None, reserve=None):
    now = now or datetime.now()
    skipped = unreadable_dirs(src)
    for rel in skipped:
        say(f"[!] 권한이 없어 백업하지 못하는 폴더: {rel}")
    if copy_links:
        followed, linked = classify_symlinks(src, allowed_link_roots)
        say(f"[*] 허용 폴더 안의 심볼릭 링크 {len(followed):,}개는 실제 파일로 복사합니다")
        if linked:
            say(f"[!] 허용 밖·깨진·중복·폴더 심볼릭 링크 {len(linked):,}개는 건너뜁니다 (기존 백업 사본 유지)")
    else:
        linked = external_symlinks(src)
        if linked:
            say(f"[*] 매체 밖을 가리키는 심볼릭 링크 {len(linked):,}개는 백업에서 건너뜁니다 (기존 백업 사본 유지)")
    excludes = list(EXCLUDES if base_excludes is None else base_excludes) \
        + list(extra_excludes) + [_exclude_pattern(rel) for rel in skipped + linked]
    need = RESERVE if reserve is None else reserve

    plan = rsync(src, dst, excludes, "--dry-run", copy_links=copy_links)
    moves = find_moves(src, dst, plan)
    if moves and dry_run:
        say(f"[*] {dst}: 이 중 위치만 바뀐 {len(moves):,}개는 복사하지 않고 옮깁니다")
    elif moves:
        say(f"[*] {dst}: 위치만 바뀐 {apply_moves(dst, moves):,}개를 새 위치로 옮김")
        plan = rsync(src, dst, excludes, "--dry-run", copy_links=copy_links)
    removed = [x for x in plan["deleted"] if not x.endswith("/")]   # 빈 폴더는 세지 않음
    say(f"[*] {src} → {dst}: 복사 {len(plan['copied']):,}개 ({plan['bytes'] / 1e6:,.1f}MB), 삭제 반영 {len(removed):,}개")
    if dry_run:
        free = _free_space(dst)
        estimated_bytes, estimated_removed = plan["bytes"], removed
        if moves:
            moved_new, moved_old = {new for _, new in moves}, {old for old, _ in moves}
            estimated_removed = [x for x in removed if x not in moved_old]
            remain = [x for x in plan["copied"] if x not in moved_new]
            estimated_bytes = 0
            for rel in remain:
                try:
                    st = os.stat(Path(src, rel))   # -L 로 따라가는 심볼릭 링크는 대상 파일 크기
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    estimated_bytes += st.st_size
            say(f"    ↳ 위치 이동 {len(moves):,}개 제외 → 실제 복사 예상 {len(remain):,}개 ({estimated_bytes / 1e6:,.1f}MB), "
                f"삭제 예상 {len(estimated_removed):,}개, 여유 공간 {free / 1e9:.1f}GB")
        else:
            say(f"    ↳ 여유 공간 {free / 1e9:.1f}GB")
        if estimated_removed:
            sample = ", ".join(estimated_removed[:8]) + (" …" if len(estimated_removed) > 8 else "")
            say(f"    ↳ *deleting 예상 {len(estimated_removed):,}개: {sample}")
        if len(estimated_removed) > MAX_DELETE and not force:
            say(f"[!] 지워질 파일이 {len(estimated_removed):,}개(MAX_DELETE {MAX_DELETE:,}) — --force 없으면 실제 실행은 멈춥니다")
        if free < estimated_bytes + need:
            say(f"[!] 여유 공간 부족: 필요 {estimated_bytes / 1e9:.1f}GB + 여유 {need / 1e9:.1f}GB, 현재 {free / 1e9:.1f}GB")
        return plan
    if len(removed) > MAX_DELETE and not force:
        raise BackupError(f"지워질 파일이 {len(removed):,}개로 너무 많아 멈췄습니다. "
                          "맞다면 tools/disk_backup.py --force 로 실행하세요")
    if _free_space(dst) < plan["bytes"] + need:
        raise BackupError(f"백업 디스크({dst}) 공간이 모자랍니다 (필요 {plan['bytes'] / 1e9:.1f}GB + 여유 {need / 1e9:.1f}GB)")

    deleted_base = Path(deleted_root) if deleted_root else (dst / DELETED_DIR)
    stamp = now.strftime(STAMP_FORMAT) + (f"-{stamp_suffix}" if stamp_suffix else "")
    done = rsync(src, dst, excludes, "--backup", f"--backup-dir={deleted_base / stamp}", copy_links=copy_links)
    prune_folder(deleted_base, now)
    say(f"[+] 완료: 복사 {len(done['copied']):,}개, 삭제 반영 {len(done['deleted']):,}개, "
        f"남은 공간 {_free_space(dst) / 1e9:.1f}GB")
    return done


def run(force=False):
    """1차(data1→backup1) · 2차(data1+data2/Pictures→MyPassport) · backup2 미러를 차례로 하고 각각 결과를 남깁니다.
    1차가 실패해도 2차·미러는 따로 시도하고, 실패한 것을 돌려줍니다."""
    if disk_detach.active():
        say("[i] 디스크 분리 준비 중이라 백업을 건너뜁니다")
        return
    if staff_hold.held("cloud"):
        say("[i] Cloud 일시 정지 중이라 백업을 건너뜁니다")
        return
    started = now_text()
    write_status(state="running", started_at=started)
    errors = []
    try:
        src, dst = load_disks()
        done = backup(src, dst, force=force)
        finished = now_text()
        write_status(state="done", started_at=started, finished_at=finished, last_ok=finished, bytes=done["bytes"],
                     copied=len(done["copied"]), deleted=len(done["deleted"]), free=_free_space(dst))
    except BaseException as exc:
        message = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
        write_status(state="failed", started_at=started, finished_at=now_text(), message=message)
        if not isinstance(exc, Exception):   # 중단 신호(SIGTERM·KeyboardInterrupt)는 그대로 멈춥니다
            raise
        errors.append(exc)
    for step in (run_second, run_backup_sd):
        try:
            step(force)
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise errors[0]


def _second_jobs(plan, force):
    """2차 통합 백업의 두 복사 작업: (이름, 함수). data2/Pictures 가드는 두 번째 작업 안에서 확인합니다."""
    dst = plan["dst"]
    pictures2 = second_pictures2_dir(dst)
    return [
        ("data1", lambda: backup(plan["data1"], dst, force=force, copy_links=True,
                                 allowed_link_roots=plan["allowed_roots"],
                                 extra_excludes=_second_data1_excludes(dst), stamp_suffix="data1")),
        ("data2/Pictures", lambda: (require_pictures2(plan["pictures2"]),
                                    backup(plan["pictures2"], pictures2, force=force, extra_excludes=["/.incoming/"],
                                           deleted_root=dst / DELETED_DIR, stamp_suffix="data2"))[1]),
    ]


def run_second(force=False):
    """data1(+동영상 심링크 추적) + data2/Pictures → MyPassport/myAgent_backup/ 통합 백업.
    두 원본 중 하나가 실패해도 다른 하나는 시도하고, 공용 .backup_deleted 에 -data1 / -data2 로 보관합니다."""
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
        plan = load_second()
        if not plan:
            return
        dst = plan["dst"]
        dst.mkdir(parents=True, exist_ok=True)
        totals, errors = {"bytes": 0, "copied": 0, "deleted": 0}, []
        for label, job in _second_jobs(plan, force):
            try:
                done = job()
                totals["bytes"] += done["bytes"]
                totals["copied"] += len(done["copied"])
                totals["deleted"] += len(done["deleted"])
            except Exception as exc:
                say(f"[!] 2차 {label} 백업 실패: {exc}")
                errors.append((label, exc))
        backup1 = plan.get("backup1")
        if backup1 and disks.state({"path": str(backup1)})[0] == "on":
            offload_deleted(backup1, dst)
        finished = now_text()
        if errors:
            label, exc = errors[0]
            if isinstance(exc, BackupError):
                raise BackupError(f"{label}: {exc}", exc.detail) from exc
            raise exc
        write_second(state="done", started_at=started, finished_at=finished, last_ok=finished,
                     bytes=totals["bytes"], copied=totals["copied"], deleted=totals["deleted"], free=_free_space(dst))
    except BaseException as exc:
        message = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
        write_second(state="failed", started_at=started, finished_at=now_text(), message=message)
        if isinstance(exc, BackupError):
            raise BackupError(f"2차 백업: {exc}", exc.detail) from exc
        raise


def run_backup_sd(force=False):
    """data2 전체 → backup2 1:1 미러."""
    if not disks.load_backup_sd_config()["path"]:
        return
    if disk_detach.active():
        say("[i] 디스크 분리 준비 중이라 backup2 미러를 건너뜁니다")
        return
    if staff_hold.held("cloud"):
        say("[i] Cloud 일시 정지 중이라 backup2 미러를 건너뜁니다")
        return
    started = now_text()
    write_backup_sd(state="running", started_at=started)
    try:
        loaded = load_backup_sd()
        if not loaded:
            return
        src, dst = loaded
        require_tree(src / VIDEOS_DIR, VIDEOS_DIR, VIDEOS_MIN_FILES, VIDEOS_MIN_BYTES)
        require_pictures2(src / PICTURES_DIR)
        dst.mkdir(parents=True, exist_ok=True)
        done = backup(src, dst, force=force, base_excludes=BACKUP_SD_EXCLUDES, stamp_suffix="backup2")
        finished = now_text()
        write_backup_sd(state="done", started_at=started, finished_at=finished, last_ok=finished,
                        bytes=done["bytes"], copied=len(done["copied"]), deleted=len(done["deleted"]),
                        free=_free_space(dst))
    except BaseException as exc:
        message = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
        write_backup_sd(state="failed", started_at=started, finished_at=now_text(), message=message)
        if isinstance(exc, BackupError):
            raise BackupError(f"backup2 미러: {exc}", exc.detail) from exc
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


def dry_run_all():
    """아무것도 바꾸지 않고 1차 · 2차 통합 · backup2 미러가 할 일을 차례로 확인합니다."""
    src, dst = load_disks()
    backup(src, dst, dry_run=True)
    second = load_second()
    if second:
        backup(second["data1"], second["dst"], dry_run=True, copy_links=True,
               allowed_link_roots=second["allowed_roots"], extra_excludes=_second_data1_excludes(second["dst"]),
               stamp_suffix="data1")
        require_pictures2(second["pictures2"])
        backup(second["pictures2"], second_pictures2_dir(second["dst"], dry_run=True), dry_run=True,
               extra_excludes=["/.incoming/"], deleted_root=second["dst"] / DELETED_DIR, stamp_suffix="data2")
    sd = load_backup_sd()
    if sd:
        src2, dst2 = sd
        require_tree(src2 / VIDEOS_DIR, VIDEOS_DIR, VIDEOS_MIN_FILES, VIDEOS_MIN_BYTES)
        require_pictures2(src2 / PICTURES_DIR)
        backup(src2, dst2, dry_run=True, base_excludes=BACKUP_SD_EXCLUDES, stamp_suffix="backup2")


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
                dry_run_all()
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
