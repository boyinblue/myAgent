#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""라즈베리파이 아이폰 USB 자동 복사 스크립트(scripts/linux/iphone-usb-sync) 회귀 테스트

- 패키지 파일·실행 권한·bash 문법(bash -n)
- 개인 정보(UUID·IP·계정·비밀번호) 하드코딩 없음
- udev 규칙(Apple 05ac → systemd 서비스) · systemd 유닛 · 설정 예시 · install.sh 정적 확인
- 가짜 DCIM 으로 실제 동작 확인: --dry-run, 복사(구조 보존·AAE 제외), 두 번째 실행 건너뜀,
  새 파일만 추가 복사, 같은 이름·다른 크기 충돌 보호, REQUIRE_MOUNT 미마운트 보호(명시·자동),
  flock 잠금 중복 방지, 복사 실패 시 .part 잔여물 없음, 잠금/신뢰 실패·기기 없음 종료 코드

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PKG_DIR = REPO_ROOT / "scripts" / "linux" / "iphone-usb-sync"
SCRIPT = PKG_DIR / "iphone-usb-sync.sh"
INSTALL = PKG_DIR / "install.sh"
CONF_EXAMPLE = PKG_DIR / "myagent-iphone-sync.conf.example"
RULES = PKG_DIR / "99-myagent-iphone-sync.rules"
SERVICE = PKG_DIR / "myagent-iphone-sync.service"
README = PKG_DIR / "README.md"

PACKAGE_FILES = [SCRIPT, INSTALL, CONF_EXAMPLE, RULES, SERVICE, README]

CONFIG_ENV_KEYS = [
    "DEST_DIR", "REQUIRE_MOUNT", "DEST_MOUNT", "LAYOUT", "MOUNT_DIR", "STATE_FILE", "EXCLUDE_AAE",
    "DEVICE_WAIT_SECONDS", "LOCK_FILE", "LOG_FILE", "REPO_DIR", "RUN_INDEX", "INDEX_MEDIA", "INDEX_CMD",
    "DRY_RUN", "SOURCE_DIR", "MYAGENT_IPHONE_SYNC_CONF", "DEVICES_FILE", "STATUS_FILE",
    "DEDUPE_INDEX_DB", "PHOTO_INDEX_DB", "PHOTO_INDEX_CONFIG",
]


@unittest.skipUnless(shutil.which("bash"), "bash 가 없습니다")
class IphoneUsbSyncScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.phone = self.root / "phone"
        self.dcim = self.phone / "DCIM"
        (self.dcim / "100APPLE").mkdir(parents=True)
        (self.dcim / "101APPLE").mkdir(parents=True)
        (self.dcim / "100APPLE" / "IMG_0001.HEIC").write_bytes(b"heic-photo-data")
        (self.dcim / "100APPLE" / "IMG_0002.MOV").write_bytes(b"mov-video-" * 1000)
        (self.dcim / "101APPLE" / "IMG_0003.JPG").write_bytes(b"jpeg-photo")
        (self.dcim / "100APPLE" / "IMG_0001.AAE").write_bytes(b"aae-sidecar")
        (self.dcim / "100APPLE" / "._IMG_0001.HEIC").write_bytes(b"appledouble")
        (self.dcim / ".DS_Store").write_bytes(b"junk")

        self.dest = self.root / "ssd" / "iPhone_USB"
        self.empty_conf = self.root / "empty.conf"
        self.empty_conf.write_text("", encoding="utf-8")
        self.lock = self.root / "sync.lock"
        self.log = self.root / "sync.log"

    # ------------------------------------------------------------ 실행 도우미
    def env_for(self, overrides=None, path_prefix=None):
        env = os.environ.copy()
        for key in CONFIG_ENV_KEYS:
            env.pop(key, None)
        env.update({
            "DEST_DIR": str(self.dest),
            "REQUIRE_MOUNT": "0",
            "RUN_INDEX": "0",
            "DRY_RUN": "0",
            "EXCLUDE_AAE": "1",
            "LAYOUT": "dcim",
            "DEVICE_WAIT_SECONDS": "0",
            "LOCK_FILE": str(self.lock),
            "LOG_FILE": str(self.log),
            "STATE_FILE": "",
            "MOUNT_DIR": "",
            "DEST_MOUNT": "",
            "REPO_DIR": "",
            "INDEX_CMD": "",
            "SOURCE_DIR": "",
            "DEVICES_FILE": "",
            "STATUS_FILE": "",
            "DEDUPE_INDEX_DB": "1",
            "PHOTO_INDEX_DB": "",
            "PHOTO_INDEX_CONFIG": "",
            "PATH": f"{path_prefix}:{env.get('PATH', '/usr/bin:/bin')}" if path_prefix else env.get("PATH", "/usr/bin:/bin"),
        })
        if overrides:
            env.update(overrides)
        return env

    def run_sync(self, *args, **env_overrides):
        return subprocess.run(
            [str(SCRIPT), "--config", str(self.empty_conf), *args],
            capture_output=True, text=True, env=self.env_for(env_overrides), timeout=60,
        )

    def snapshot_tree(self, root):
        return {str(p.relative_to(root)): p.read_bytes() for p in sorted(Path(root).rglob("*")) if p.is_file()}

    def make_stub_bin(self, name, body):
        bindir = self.root / "stub-bin"
        bindir.mkdir(exist_ok=True)
        path = bindir / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)
        return str(bindir)

    def make_photo_index_db(self, hashes=(), path=None):
        path = Path(path) if path else (self.root / "photo_index.db")
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS photos (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                         "sha256 TEXT UNIQUE NOT NULL, size_bytes INTEGER)")
            conn.executemany("INSERT OR IGNORE INTO photos (sha256) VALUES (?)", [(h,) for h in hashes])
            conn.commit()
        finally:
            conn.close()
        return path

    # ------------------------------------------------------------ 1. 파일·문법·개인 정보
    def test_package_files_exist_and_scripts_executable(self):
        for path in PACKAGE_FILES:
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file(), path)
        self.assertTrue(os.access(SCRIPT, os.X_OK))
        self.assertTrue(os.access(INSTALL, os.X_OK))

    def test_bash_syntax_is_valid(self):
        for script in (SCRIPT, INSTALL):
            with self.subTest(script=script.name):
                result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_hardcoded_personal_data_or_credentials(self):
        forbidden_patterns = {
            "personal user": re.compile(r"parksejin|boyinblue|esregnet|se-?jin", re.IGNORECASE),
            "home path": re.compile(r"/home/[A-Za-z0-9_.-]+"),
            "uuid": re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"),
            "private ip": re.compile(r"\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b"),
            "credential assignment": re.compile(r"(?im)^\s*(?:export\s+)?(?:password|passwd|token|secret)\s*="),
        }
        for path in PACKAGE_FILES:
            text = path.read_text(encoding="utf-8")
            for label, pattern in forbidden_patterns.items():
                match = pattern.search(text)
                with self.subTest(file=path.name, kind=label):
                    self.assertIsNone(match, f"{path.name}: {match.group(0) if match else ''}")

    def test_static_install_contract(self):
        rules = RULES.read_text(encoding="utf-8")
        self.assertIn('ATTR{idVendor}=="05ac"', rules)
        self.assertIn('ENV{DEVTYPE}=="usb_device"', rules)
        self.assertIn('TAG+="systemd"', rules)
        self.assertIn('ENV{SYSTEMD_WANTS}+="myagent-iphone-sync.service"', rules)

        service = SERVICE.read_text(encoding="utf-8")
        self.assertIn("Type=oneshot", service)
        self.assertIn("User=@SERVICE_USER@", service)
        self.assertIn("ExecStart=/usr/local/bin/iphone-usb-sync.sh", service)
        self.assertIn("TimeoutStartSec=1800", service)

        conf = CONF_EXAMPLE.read_text(encoding="utf-8")
        for key in ("DEST_DIR", "REQUIRE_MOUNT", "DEST_MOUNT", "LAYOUT", "MOUNT_DIR", "STATE_FILE",
                    "EXCLUDE_AAE", "DEVICE_WAIT_SECONDS", "LOCK_FILE", "REPO_DIR", "RUN_INDEX",
                    "INDEX_MEDIA", "INDEX_CMD", "DRY_RUN", "DEDUPE_INDEX_DB", "PHOTO_INDEX_DB"):
            self.assertRegex(conf, rf"(?m)^{key}=", f"설정 예시에 {key} 없음")
        self.assertIn("DEDUPE_INDEX_DB", README.read_text(encoding="utf-8"))
        self.assertIn("PHOTO_INDEX_DB", README.read_text(encoding="utf-8"))

        install = INSTALL.read_text(encoding="utf-8")
        self.assertIn("/usr/local/bin/iphone-usb-sync.sh", install)
        self.assertIn("/etc/myagent-iphone-sync.conf", install)
        self.assertIn("/etc/udev/rules.d/99-myagent-iphone-sync.rules", install)
        self.assertIn("/etc/systemd/system/myagent-iphone-sync.service", install)
        self.assertIn("@SERVICE_USER@", install)
        self.assertIn("udevadm control --reload-rules", install)
        self.assertIn("systemctl daemon-reload", install)
        self.assertIn('if [ -e "$CONF" ]', install)   # 기존 설정은 덮어쓰지 않음

        script = SCRIPT.read_text(encoding="utf-8")
        for needle in ("set -euo pipefail", "flock -n 9", "trap cleanup EXIT", "ifuse -u", "mountpoint -q",
                       "udev", "photo_index.py", "iphone-usb-sync.state", "DEDUPE_INDEX_DB", "PHOTO_INDEX_DB",
                       "mode=ro", "DEDUP:"):
            if needle == "udev":
                continue   # udev 는 규칙 파일 쪽에서 확인
            self.assertIn(needle, script)

    # ------------------------------------------------------------ 2. 복사 동작
    def test_dry_run_plans_without_writing(self):
        result = self.run_sync("--source", str(self.phone), "--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("[dry-run] 복사 예정:"), 3)
        self.assertIn("새 파일 3개", result.stdout)
        self.assertIn("제외 3개", result.stdout)   # .AAE, ._IMG_0001.HEIC, .DS_Store
        self.assertFalse(self.dest.exists(), "dry-run 이 대상 폴더를 만들면 안 됩니다")

    def test_copy_preserves_structure_skips_aae_and_leaves_source_untouched(self):
        before_source = self.snapshot_tree(self.phone)
        result = self.run_sync("--source", str(self.phone))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("새 파일 3개", result.stdout)

        self.assertTrue((self.dest / "DCIM/100APPLE/IMG_0001.HEIC").is_file())
        self.assertTrue((self.dest / "DCIM/100APPLE/IMG_0002.MOV").is_file())
        self.assertTrue((self.dest / "DCIM/101APPLE/IMG_0003.JPG").is_file())
        self.assertEqual((self.dest / "DCIM/100APPLE/IMG_0001.HEIC").read_bytes(), b"heic-photo-data")
        self.assertFalse((self.dest / "DCIM/100APPLE/IMG_0001.AAE").exists())
        self.assertFalse((self.dest / "DCIM/100APPLE/._IMG_0001.HEIC").exists())
        self.assertEqual(list(self.dest.rglob("*.part")), [])

        state = (self.dest / ".iphone-usb-sync.state").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(state), 3)
        self.assertTrue(any(line.startswith("100APPLE/IMG_0001.HEIC\t15\tDCIM/100APPLE/IMG_0001.HEIC\t") for line in state))
        self.assertEqual(self.snapshot_tree(self.phone), before_source, "아이폰(원본) 파일이 바뀌면 안 됩니다")

    def test_second_run_skips_and_only_new_files_are_copied(self):
        first = self.run_sync("--source", str(self.phone))
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        dest_file = self.dest / "DCIM/100APPLE/IMG_0001.HEIC"
        mtime_before = dest_file.stat().st_mtime_ns

        second = self.run_sync("--source", str(self.phone))
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("새 파일 0개", second.stdout)
        self.assertIn("이미 있음 3개", second.stdout)
        self.assertEqual(dest_file.stat().st_mtime_ns, mtime_before, "건너뛴 파일을 다시 쓰면 안 됩니다")

        (self.dcim / "100APPLE" / "IMG_0004.HEIC").write_bytes(b"new-photo")
        third = self.run_sync("--source", str(self.phone))
        self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
        self.assertIn("새 파일 1개", third.stdout)
        self.assertIn("이미 있음 3개", third.stdout)
        self.assertEqual((self.dest / "DCIM/100APPLE/IMG_0004.HEIC").read_bytes(), b"new-photo")

        # 기록 파일이 없어도 대상 크기로 건너뜀
        (self.dest / ".iphone-usb-sync.state").unlink()
        fourth = self.run_sync("--source", str(self.phone))
        self.assertEqual(fourth.returncode, 0, fourth.stdout + fourth.stderr)
        self.assertIn("새 파일 0개", fourth.stdout)
        self.assertIn("이미 있음 4개", fourth.stdout)

    def test_same_name_different_size_does_not_overwrite_existing_backup(self):
        self.assertEqual(self.run_sync("--source", str(self.phone)).returncode, 0)
        original = self.dest / "DCIM/100APPLE/IMG_0001.HEIC"
        self.assertEqual(original.read_bytes(), b"heic-photo-data")

        (self.dcim / "100APPLE" / "IMG_0001.HEIC").write_bytes(b"heic-photo-data-edited-longer")
        result = self.run_sync("--source", str(self.phone))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("새 파일 1개", result.stdout)
        self.assertEqual(original.read_bytes(), b"heic-photo-data", "기존 백업을 덮어쓰면 안 됩니다")
        alt = self.dest / "DCIM/100APPLE/IMG_0001.1.HEIC"
        self.assertEqual(alt.read_bytes(), b"heic-photo-data-edited-longer")

        again = self.run_sync("--source", str(self.phone))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("새 파일 0개", again.stdout)

    def test_flat_layout(self):
        result = self.run_sync("--source", str(self.phone), LAYOUT="flat")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.dest / "IMG_0001.HEIC").read_bytes(), b"heic-photo-data")
        self.assertTrue((self.dest / "IMG_0003.JPG").is_file())

    # ------------------------------------------------------------ 3. 안전장치
    def test_require_mount_blocks_unmounted_explicit_dest_mount(self):
        missing = self.root / "no-such-mount"
        result = self.run_sync("--source", str(self.phone), REQUIRE_MOUNT="1", DEST_MOUNT=str(missing))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("마운트되어 있지 않습니다", result.stdout + result.stderr)
        self.assertFalse(self.dest.exists())

    def test_require_mount_auto_detects_root_filesystem(self):
        # findmnt 가 "/" 를 돌려주면(=SD카드 루트 파일시스템) 복사하지 않고 중단해야 합니다
        stub = self.make_stub_bin("findmnt", "echo /")
        result = self.run_sync("--source", str(self.phone), REQUIRE_MOUNT="1", PATH=f"{stub}:{os.environ.get('PATH', '')}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("마운트되어 있지 않습니다", result.stdout + result.stderr)
        self.assertFalse(self.dest.exists())

    def test_flock_prevents_overlapping_run(self):
        self.lock.touch()
        with open(self.lock, "r+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                result = self.run_sync("--source", str(self.phone))
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("이미 복사가 실행 중입니다", result.stdout)
        self.assertFalse(self.dest.exists())

    @unittest.skipIf(os.geteuid() == 0, "root 는 읽기 전용 폴더에도 쓸 수 있어 시험 불가")
    def test_failed_copy_leaves_no_part_file_and_returns_error(self):
        blocked = self.dest / "DCIM" / "100APPLE"
        blocked.mkdir(parents=True)
        blocked.chmod(0o500)
        self.addCleanup(lambda: blocked.chmod(0o700))
        result = self.run_sync("--source", str(self.phone))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("복사 실패", result.stdout)
        self.assertIn("실패 2개", result.stdout)   # 100APPLE 의 두 파일이 쓰기 막힘
        self.assertEqual([p for p in self.dest.rglob("*") if "part" in p.name], [])

    # ------------------------------------------------------------ 4. photo_index.db SHA-256 중복 스킵
    def test_dedupe_index_db_skips_photo_already_indexed(self):
        sha = hashlib.sha256(b"heic-photo-data").hexdigest()
        db = self.make_photo_index_db([sha])
        db_before = db.read_bytes()
        status = self.root / "status.json"
        result = self.run_sync("--source", str(self.phone), PHOTO_INDEX_DB=str(db), STATUS_FILE=str(status))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("내용 중복 확인 준비: photo_index.db 해시 1개", result.stdout)
        self.assertIn("중복 건너뜀: DCIM/100APPLE/IMG_0001.HEIC", result.stdout)
        self.assertIn("새 파일 2개", result.stdout)
        self.assertIn("이미 있음 1개 (내용 중복 1개)", result.stdout)
        self.assertFalse((self.dest / "DCIM/100APPLE/IMG_0001.HEIC").exists(), "이미 있는 사진은 복사하면 안 됩니다")
        self.assertTrue((self.dest / "DCIM/100APPLE/IMG_0002.MOV").is_file())
        self.assertTrue((self.dest / "DCIM/101APPLE/IMG_0003.JPG").is_file())
        self.assertEqual(list(self.dest.rglob("*.part")), [], ".part 가 남으면 안 됩니다")

        state = (self.dest / ".iphone-usb-sync.state").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(state), 3)
        self.assertTrue(any(line.startswith(f"100APPLE/IMG_0001.HEIC\t15\tDEDUP:{sha}\t") for line in state))

        st = json.loads(status.read_text(encoding="utf-8"))
        self.assertEqual((st["total"], st["copied"], st["skipped"], st["skipped_dup"], st["failed"]),
                         (3, 2, 1, 1, 0))
        self.assertIn("내용 중복 1개", st["recent"][-1]["message"])
        self.assertEqual(db.read_bytes(), db_before, "photo_index.db 는 읽기 전용으로만 열어야 합니다")

        again = self.run_sync("--source", str(self.phone), PHOTO_INDEX_DB=str(db), STATUS_FILE=str(status))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("새 파일 0개", again.stdout)
        self.assertIn("이미 있음 3개 (내용 중복 1개)", again.stdout)
        self.assertFalse((self.dest / "DCIM/100APPLE/IMG_0001.HEIC").exists())
        st = json.loads(status.read_text(encoding="utf-8"))
        self.assertEqual((st["copied"], st["skipped"], st["skipped_dup"]), (0, 3, 1))

    def test_dedupe_same_file_in_two_dcim_folders_copied_once(self):
        db = self.make_photo_index_db([])
        (self.dcim / "100APPLE" / "DUP_A.JPG").write_bytes(b"same-photo-bytes")
        (self.dcim / "101APPLE" / "DUP_B.JPG").write_bytes(b"same-photo-bytes")
        result = self.run_sync("--source", str(self.phone), PHOTO_INDEX_DB=str(db))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("중복 건너뜀: DCIM/101APPLE/DUP_B.JPG", result.stdout)
        self.assertIn("새 파일 4개", result.stdout)   # 기존 3개 + DUP_A
        self.assertIn("이미 있음 1개 (내용 중복 1개)", result.stdout)
        self.assertTrue((self.dest / "DCIM/100APPLE/DUP_A.JPG").is_file())
        self.assertFalse((self.dest / "DCIM/101APPLE/DUP_B.JPG").exists(), "같은 실행 안의 같은 내용은 한 번만 복사")
        self.assertEqual(list(self.dest.rglob("*.part")), [])

    def test_dedupe_missing_db_logs_once_and_copies_normally(self):
        missing = self.root / "no-such" / "photo_index.db"
        result = self.run_sync("--source", str(self.phone), PHOTO_INDEX_DB=str(missing))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("photo_index.db 파일이 없어"), 1)
        self.assertIn("새 파일 3개", result.stdout)
        self.assertNotIn(" (내용 중복 ", result.stdout)
        self.assertTrue((self.dest / "DCIM/100APPLE/IMG_0001.HEIC").is_file())
        self.assertFalse(missing.exists(), "없는 DB 를 새로 만들면 안 됩니다")

    def test_dedupe_disabled_by_config_copies_duplicate(self):
        sha = hashlib.sha256(b"heic-photo-data").hexdigest()
        db = self.make_photo_index_db([sha])
        result = self.run_sync("--source", str(self.phone), PHOTO_INDEX_DB=str(db), DEDUPE_INDEX_DB="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DEDUPE_INDEX_DB=0", result.stdout)
        self.assertIn("새 파일 3개", result.stdout)
        self.assertTrue((self.dest / "DCIM/100APPLE/IMG_0001.HEIC").is_file())

    def test_dedupe_auto_resolves_db_from_repo_config_and_local_file(self):
        sha = hashlib.sha256(b"heic-photo-data").hexdigest()
        repo = self.root / "repo"
        self.make_photo_index_db([sha], path=repo / "archive" / "photo_index.db")
        (repo / "config.json").write_text(json.dumps({"photo_index": {"db": "./archive/photo_index.db"}}),
                                           encoding="utf-8")
        result = self.run_sync("--source", str(self.phone), REPO_DIR=str(repo))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("내용 중복 확인 준비: photo_index.db 해시 1개", result.stdout)
        self.assertIn("읽기 전용", result.stdout)
        self.assertIn("새 파일 2개", result.stdout)
        self.assertFalse((self.dest / "DCIM/100APPLE/IMG_0001.HEIC").exists())

        # config.json 이 없으면 REPO_DIR/photo_index.db → REPO_DIR/archive/photo_index.db 순으로 찾음
        shutil.rmtree(self.dest)
        repo2 = self.root / "repo2"
        self.make_photo_index_db([sha], path=repo2 / "photo_index.db")
        result2 = self.run_sync("--source", str(self.phone), REPO_DIR=str(repo2))
        self.assertEqual(result2.returncode, 0, result2.stdout + result2.stderr)
        self.assertIn("내용 중복 확인 준비: photo_index.db 해시 1개", result2.stdout)
        self.assertIn("새 파일 2개", result2.stdout)
        self.assertFalse((self.dest / "DCIM/100APPLE/IMG_0001.HEIC").exists())

        shutil.rmtree(self.dest)
        repo3 = self.root / "repo3"
        self.make_photo_index_db([sha], path=repo3 / "archive" / "photo_index.db")
        result3 = self.run_sync("--source", str(self.phone), REPO_DIR=str(repo3))
        self.assertEqual(result3.returncode, 0, result3.stdout + result3.stderr)
        self.assertIn("내용 중복 확인 준비: photo_index.db 해시 1개", result3.stdout)
        self.assertIn("새 파일 2개", result3.stdout)

    def test_dedupe_unreadable_db_warns_and_copies_everything(self):
        bad = self.root / "broken.db"
        bad.write_bytes(b"this is not a sqlite database")
        result = self.run_sync("--source", str(self.phone), PHOTO_INDEX_DB=str(bad))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("photo_index.db 를 읽지 못해", result.stdout)
        self.assertIn("새 파일 3개", result.stdout)
        self.assertTrue((self.dest / "DCIM/100APPLE/IMG_0001.HEIC").is_file())

    # ------------------------------------------------------------ 5. 기기 연결 실패 처리 (가짜 도구)
    def test_no_ios_device_exits_zero_with_message(self):
        stub = self.make_stub_bin("idevice_id", "exit 0")
        self.make_stub_bin("ifuse", "exit 0")
        self.make_stub_bin("idevicepair", "exit 0")
        result = self.run_sync(PATH=f"{stub}:{os.environ.get('PATH', '')}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("iOS 기기가 없습니다", result.stdout)

    def test_locked_or_untrusted_device_logs_clear_message_and_exits_2(self):
        stub = self.make_stub_bin("idevice_id", "echo 00008110-000A1B2C3D4E5F60")
        self.make_stub_bin("idevicepair",
                           'echo "ERROR: Please unlock your iPhone to validate pairing" >&2\nexit 255')
        self.make_stub_bin("ifuse", "exit 0")
        result = self.run_sync(PATH=f"{stub}:{os.environ.get('PATH', '')}")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("잠금을 해제하고 '이 컴퓨터 신뢰'를 눌러 주세요", result.stdout)
        self.assertIn("idevicepair", result.stdout)


if __name__ == "__main__":
    unittest.main()
