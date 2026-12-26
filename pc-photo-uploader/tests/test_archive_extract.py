#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""압축 일괄 해제 — 하위 폴더 .zip 안전 해제 · 성공 시에만 원본 삭제 (v1.1.11) 회귀 테스트.

  · 재귀 탐색(대소문자 무시 · 심볼릭 링크 · $RECYCLE.BIN · System Volume Information 제외)
  · 단일 최상위 폴더 → zip 부모 폴더에 해제 / 여러 파일 → <zip_stem>/ 폴더에 해제
  · Zip Slip(경로 탈출 · 드라이브 경로 · 절대 경로 · 목적 폴더 안 심볼릭 링크 탈출) 차단 + 원본 보존
  · 손상(BadZipFile · CRC 오류) · 암호화 zip 실패 시 원본 보존 · 실패한 시도 rollback
  · 한글 파일명(cp949 · UTF-8 플래그) 해제
  · 이름 충돌 시 덮어쓰지 않고 _1, _2 … 로 저장 · 폴더 자리 파일 충돌은 실패 + 원본 보존
  · 전량 성공 시에만 원본 삭제(기본 휴지통, 영구 삭제는 옵션 체크 시에만) · 삭제 실패 안내
  · GUI 확인 창(수 · 총 용량 · 샘플 경로 · "해제에 성공한 압축파일만 삭제합니다") · 완료 요약 · 버튼 배선

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import binascii
import os
import struct
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import archive_extract  # noqa: E402
import gui  # noqa: E402


# ------------------------------------------------------------------ 테스트 도우미
_DOS_DATE = 0x21   # 1980-01-01


def build_raw_zip(path, entries):
    """ZIP 파일을 바이트 단위로 직접 만든다 (cp949 파일명 · 암호화 플래그 · 잘못된 CRC 시험용).

    entries: [(name, data, flags)] — name 은 str(UTF-8 로 인코딩) 또는 bytes,
    data 는 bytes, flags 는 general purpose bit flags. 또는 {"name","data","flags","crc"} dict.
    """
    records = []
    out = bytearray()
    for item in entries:
        if isinstance(item, dict):
            name = item["name"]
            data = item["data"]
            flags = item.get("flags", 0)
            crc = item.get("crc", binascii.crc32(data) & 0xFFFFFFFF)
        else:
            name, data, flags = item
            crc = binascii.crc32(data) & 0xFFFFFFFF
        if isinstance(name, str):
            name = name.encode("utf-8")
        offset = len(out)
        out += struct.pack("<4sHHHHHIIIHH", b"PK\x03\x04", 20, flags, 0, 0, _DOS_DATE,
                           crc, len(data), len(data), len(name), 0)
        out += name + data
        records.append((name, flags, crc, len(data), offset))
    cd_start = len(out)
    for name, flags, crc, size, offset in records:
        out += struct.pack("<4sHHHHHHIIIHHHHHII", b"PK\x01\x02", 20, 20, flags, 0, 0, _DOS_DATE,
                           crc, size, size, len(name), 0, 0, 0, 0, 0, offset)
        out += name
    cd_size = len(out) - cd_start
    out += struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, len(records), len(records), cd_size, cd_start, 0)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(bytes(out))
    return target


def make_zip(path, entries):
    """일반 zipfile 로 zip 생성 — entries: {이름: 데이터} 또는 [(이름, 데이터)] (UTF-8 이름은 자동 플래그)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    pairs = entries.items() if isinstance(entries, dict) else entries
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in pairs:
            if isinstance(data, str):
                data = data.encode("utf-8")
            zf.writestr(name, data)
    return target


class ArchiveBaseCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "hdd"
        self.root.mkdir()
        self.delete_calls = []

    def fake_delete(self, path, *, permanent=False):
        """기본 삭제(휴지통 이동)를 흉내 냅니다 — 호출을 기록하고 파일을 제거합니다."""
        self.delete_calls.append((Path(path), bool(permanent)))
        Path(path).unlink()

    def extract(self, zip_path, **kwargs):
        with mock.patch.object(archive_extract.deleter, "delete_file", side_effect=self.fake_delete):
            return archive_extract.extract_zip(zip_path, **kwargs)

    def extract_batch(self, archives, **kwargs):
        with mock.patch.object(archive_extract.deleter, "delete_file", side_effect=self.fake_delete):
            return archive_extract.extract_archives(archives, **kwargs)

    def make_symlink(self, target, link):
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("이 환경에서는 심볼릭 링크를 만들 수 없습니다")
        return Path(link)


# ------------------------------------------------------------------ 탐색
class ScanArchivesTest(ArchiveBaseCase):
    def test_is_archive_name_case_insensitive(self):
        for name in ("a.zip", "a.ZIP", "a.Zip", "photos.2020.zip", ".zip"):
            self.assertTrue(archive_extract.is_archive_name(name), name)
        for name in ("a.zipx", "a.7z", "a.rar", "zip", "a.txt", "a.zip.bak", "zip.jpg"):
            self.assertFalse(archive_extract.is_archive_name(name), name)

    def test_recursive_case_insensitive_and_total_size(self):
        a = make_zip(self.root / "a.zip", {"x.txt": b"12345"})                 # 5 B
        b = make_zip(self.root / "sub" / "사진.ZIP", {"x.txt": b"12345678"})      # 8 B
        c = make_zip(self.root / "sub" / "deep" / "b.Zip", {"x.txt": b"123"})   # 3 B
        (self.root / "notes.txt").write_text("not zip", encoding="utf-8")
        make_zip(self.root / "sub" / "ignored.zipx", {"x.txt": b"no"})
        scan = archive_extract.scan_archives(self.root)
        self.assertEqual({item.path for item in scan.archives}, {a, b, c})
        self.assertEqual(scan.count, 3)
        self.assertEqual(scan.paths, [item.path for item in scan.archives])
        self.assertEqual(scan.total_size, sum(item.path.stat().st_size for item in scan.archives))
        # 사이즈는 실제 파일 크기와 같습니다
        self.assertEqual({item.path: item.size for item in scan.archives},
                         {a: a.stat().st_size, b: b.stat().st_size, c: c.stat().st_size})

    def test_excludes_system_dirs_and_symlinks(self):
        real_dir = self.root / "real"
        real_zip = make_zip(real_dir / "real.zip", {"x.txt": b"1"})
        make_zip(self.root / "$RECYCLE.BIN" / "trash.zip", {"x.txt": b"1"})
        make_zip(self.root / "sub" / "System Volume Information" / "sys.zip", {"x.txt": b"1"})
        make_zip(self.root / ".Trash-1000" / "t.zip", {"x.txt": b"1"})
        self.make_symlink(real_dir, self.root / "linkdir")
        self.make_symlink(real_zip, self.root / "linkfile.zip")
        scan = archive_extract.scan_archives(self.root)
        self.assertEqual(scan.paths, [real_zip])

    def test_hidden_or_other_folders_are_still_scanned(self):
        hidden = make_zip(self.root / ".hidden" / "inside.zip", {"x.txt": b"1"})
        scan = archive_extract.scan_archives(self.root)
        self.assertEqual(scan.paths, [hidden])

    def test_missing_or_file_root_returns_empty(self):
        self.assertEqual(archive_extract.scan_archives(self.tmp / "nope").count, 0)
        self.assertEqual(archive_extract.scan_archives(self.root / "a.zip").count, 0)

    def test_skip_names_override_and_cancel(self):
        make_zip(self.root / "custom" / "x.zip", {"x.txt": b"1"})
        keep = make_zip(self.root / "sub" / "keep.zip", {"x.txt": b"1"})
        scan = archive_extract.scan_archives(self.root, skip_names={"custom"})
        self.assertEqual(scan.paths, [keep])
        scan_cancelled = archive_extract.scan_archives(self.root, cancel=lambda: True)
        self.assertEqual(scan_cancelled.count, 0)


# ------------------------------------------------------------------ 파일명 디코딩
class DecodeEntryNameTest(ArchiveBaseCase):
    def test_utf8_flag_name_is_used_as_is(self):
        path = make_zip(self.root / "kr.zip", {"앨범/사진가.jpg": b"img"})
        with zipfile.ZipFile(path) as zf:
            info = zf.infolist()[0]
            self.assertTrue(info.flag_bits & archive_extract.UTF8_FLAG)
            self.assertEqual(archive_extract.decode_entry_name(info), "앨범/사진가.jpg")

    def test_cp949_name_without_utf8_flag_is_decoded(self):
        raw_name = "앨범/한글 사진.jpg".encode("cp949")
        path = build_raw_zip(self.root / "cp949.zip", [(raw_name, b"img", 0)])
        with zipfile.ZipFile(path) as zf:
            info = zf.infolist()[0]
            self.assertFalse(info.flag_bits & archive_extract.UTF8_FLAG)
            self.assertEqual(archive_extract.decode_entry_name(info), "앨범/한글 사진.jpg")

    def test_ascii_name_is_unchanged(self):
        path = build_raw_zip(self.root / "ascii.zip", [(b"dir/photo.jpg", b"img", 0)])
        with zipfile.ZipFile(path) as zf:
            self.assertEqual(archive_extract.decode_entry_name(zf.infolist()[0]), "dir/photo.jpg")

    def test_non_cp949_bytes_fall_back_to_original_name(self):
        raw_name = b"\xff\xfe/\xff.txt"     # cp949 로 해석되지 않는 바이트
        path = build_raw_zip(self.root / "weird.zip", [(raw_name, b"data", 0)])
        with zipfile.ZipFile(path) as zf:
            info = zf.infolist()[0]
            self.assertEqual(archive_extract.decode_entry_name(info), info.filename)


# ------------------------------------------------------------------ 해제 폴더 규칙
class ExtractionRuleTest(ArchiveBaseCase):
    def test_single_top_folder_extracts_to_zip_parent(self):
        folder = self.root / "sub"
        # zip 이름(stem)과 안의 최상위 폴더 이름을 다르게 둡니다 (Windows 대소문자 무시 파일 시스템에서도 구분되도록)
        zpath = make_zip(folder / "vacation.zip", {"Album/a.jpg": b"a", "Album/nested/b.jpg": b"b"})
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.destination, folder)
        self.assertEqual(result.entries, 2)
        self.assertEqual((folder / "Album" / "a.jpg").read_bytes(), b"a")
        self.assertEqual((folder / "Album" / "nested" / "b.jpg").read_bytes(), b"b")
        self.assertFalse((folder / "vacation").exists())       # <stem> 폴더를 만들지 않음
        self.assertFalse(zpath.exists())
        self.assertEqual(self.delete_calls, [(zpath, False)])
        self.assertTrue(result.deleted)

    def test_multiple_top_level_extracts_into_stem_folder(self):
        folder = self.root / "sub"
        zpath = make_zip(folder / "photos.zip", {"a.jpg": b"a", "b/c.jpg": b"c"})
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        dest = folder / "photos"
        self.assertEqual(result.destination, dest)
        self.assertEqual((dest / "a.jpg").read_bytes(), b"a")
        self.assertEqual((dest / "b" / "c.jpg").read_bytes(), b"c")
        self.assertFalse((folder / "a.jpg").exists())
        self.assertFalse(zpath.exists())

    def test_single_root_level_file_extracts_into_stem_folder(self):
        folder = self.root / "sub"
        zpath = make_zip(folder / "one.zip", {"only.jpg": b"only"})
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.destination, folder / "one")
        self.assertEqual((folder / "one" / "only.jpg").read_bytes(), b"only")
        self.assertFalse((folder / "only.jpg").exists())

    def test_single_top_folder_with_extra_directory_entries_stays_in_parent(self):
        folder = self.root / "sub"
        zpath = make_zip(folder / "album.zip", {"Album/a.jpg": b"a"})
        with zipfile.ZipFile(zpath, "a") as zf:
            zf.writestr("Album/empty/", b"")
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.destination, folder)
        self.assertTrue((folder / "Album" / "empty").is_dir())
        self.assertTrue((folder / "Album" / "a.jpg").is_file())

    def test_two_top_level_folders_use_stem_folder(self):
        folder = self.root / "sub"
        zpath = make_zip(folder / "two.zip", {"A/a.jpg": b"a", "B/b.jpg": b"b"})
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.destination, folder / "two")
        self.assertTrue((folder / "two" / "A" / "a.jpg").is_file())
        self.assertTrue((folder / "two" / "B" / "b.jpg").is_file())
        self.assertFalse((folder / "A").exists())

    def test_backslash_separated_names_are_normalized(self):
        folder = self.root / "sub"
        zpath = build_raw_zip(folder / "win.zip", [
            (b"Album\\a.txt", b"a", 0),
            (b"Album\\sub\\b.txt", b"b", 0),
        ])
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.destination, folder)
        self.assertEqual((folder / "Album" / "a.txt").read_bytes(), b"a")
        self.assertEqual((folder / "Album" / "sub" / "b.txt").read_bytes(), b"b")

    def test_empty_zip_succeeds_and_is_deleted(self):
        folder = self.root / "sub"
        folder.mkdir(parents=True)
        zpath = folder / "empty.zip"
        with zipfile.ZipFile(zpath, "w"):
            pass
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.entries, 0)
        self.assertTrue(result.deleted)
        self.assertFalse(zpath.exists())

    def test_choose_destination_helper(self):
        zip_path = Path("/hdd/sub/x.zip")
        self.assertEqual(archive_extract.choose_destination(zip_path, [["Top", "a.jpg"]]), Path("/hdd/sub"))
        self.assertEqual(archive_extract.choose_destination(zip_path, [["a.jpg"], ["b.jpg"]]), Path("/hdd/sub/x"))
        self.assertEqual(archive_extract.choose_destination(zip_path, [["Top", "a.jpg"], ["b.jpg"]]),
                         Path("/hdd/sub/x"))
        self.assertEqual(archive_extract.choose_destination(zip_path, [["A", "a.jpg"], ["B", "b.jpg"]]),
                         Path("/hdd/sub/x"))
        self.assertEqual(archive_extract.choose_destination(zip_path, []), Path("/hdd/sub"))


# ------------------------------------------------------------------ Zip Slip
class ZipSlipTest(ArchiveBaseCase):
    def test_entry_is_unsafe_rules(self):
        for name in ("../evil.txt", "a/../../evil.txt", "..\\evil.txt", "/abs/evil.txt",
                     "\\abs\\evil.txt", "C:\\evil.txt", "c:/evil.txt", "//server/share/x",
                     "a/b/..", "bad\x00name"):
            self.assertTrue(archive_extract._entry_is_unsafe(name), name)
        for name in ("good.txt", "top/a.txt", "top/..hidden", "a..b.txt", "./top/a.txt"):
            self.assertFalse(archive_extract._entry_is_unsafe(name), name)

    def test_windows_ads_and_reserved_names_are_rejected_only_on_windows(self):
        for name in ("top/file.txt:stream", "top/CON", "NUL.txt", "com1.jpg", "aux"):
            with mock.patch.object(archive_extract.os, "name", "nt"):
                self.assertTrue(archive_extract._entry_is_unsafe(name), name)
            if os.name != "nt":
                self.assertFalse(archive_extract._entry_is_unsafe(name), name)
        with mock.patch.object(archive_extract.os, "name", "nt"):
            self.assertFalse(archive_extract._entry_is_unsafe("top/console.txt"))
            self.assertFalse(archive_extract._entry_is_unsafe("top/a.txt"))

    def test_dotdot_entry_fails_archive_and_preserves_original(self):
        folder = self.root / "sub"
        zpath = build_raw_zip(folder / "evil.zip", [
            ("top/ok.txt", b"ok", 0),
            ("../escaped.txt", b"evil", 0),
        ])
        result = self.extract(zpath)
        self.assertFalse(result.extracted)
        self.assertFalse(result.deleted)
        self.assertIn("Zip Slip", result.error)
        self.assertIn("../escaped.txt", result.error)
        self.assertFalse((folder / "escaped.txt").exists())
        self.assertFalse((self.root / "escaped.txt").exists())
        self.assertFalse((folder / "top" / "ok.txt").exists())   # 사전 검사에서 통째로 실패 — 아무것도 풀지 않음
        self.assertTrue(zpath.is_file())
        self.assertEqual(self.delete_calls, [])

    def test_absolute_and_drive_entries_fail_archive(self):
        for bad_name, label in (("/abs/evil.txt", "absolute"), ("C:\\evil.txt", "drive"),
                                ("..\\evil.txt", "backslash-dotdot")):
            with self.subTest(label=label):
                folder = self.root / f"case_{label}"
                zpath = build_raw_zip(folder / "evil.zip", [("good.txt", b"g", 0), (bad_name, b"e", 0)])
                result = self.extract(zpath)
                self.assertFalse(result.extracted)
                self.assertIn("Zip Slip", result.error)
                self.assertTrue(zpath.is_file())
                self.assertFalse((folder / "good.txt").exists())
                self.assertEqual(self.delete_calls, [])

    def test_symlink_escape_inside_destination_is_blocked(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        folder = self.root / "sub"
        album = folder / "Album"
        album.mkdir(parents=True)
        self.make_symlink(outside, album / "link")
        zpath = make_zip(folder / "slip.zip", {"Album/link/evil.txt": b"evil", "Album/ok.txt": b"ok"})
        result = self.extract(zpath)
        self.assertFalse(result.extracted)
        self.assertIn("Zip Slip", result.error)
        self.assertFalse((outside / "evil.txt").exists())
        self.assertFalse((album / "ok.txt").exists())           # rollback — 실패한 시도의 새 파일은 지움
        self.assertTrue(zpath.is_file())
        self.assertEqual(self.delete_calls, [])

    def test_stem_folder_symlink_is_rejected(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        folder = self.root / "sub"
        folder.mkdir(parents=True)
        self.make_symlink(outside, folder / "two")
        zpath = make_zip(folder / "two.zip", {"a.txt": b"a", "b.txt": b"b"})
        result = self.extract(zpath)
        self.assertFalse(result.extracted)
        self.assertIn("심볼릭 링크", result.error)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertTrue(zpath.is_file())
        self.assertEqual(self.delete_calls, [])


# ------------------------------------------------------------------ 손상 · 암호 · CRC
class BrokenArchiveTest(ArchiveBaseCase):
    def test_not_a_zip_fails_and_is_preserved(self):
        zpath = self.root / "broken.zip"
        zpath.write_bytes(b"this is not a zip file at all")
        result = self.extract(zpath)
        self.assertFalse(result.extracted)
        self.assertFalse(result.deleted)
        self.assertIn("손상된 압축파일", result.error)
        self.assertIn("BadZipFile", result.error)
        self.assertTrue(zpath.is_file())
        self.assertEqual(self.delete_calls, [])

    def test_truncated_zip_is_preserved(self):
        good = make_zip(self.root / "good.zip", {"top/a.txt": b"a" * 100})
        data = good.read_bytes()
        zpath = self.root / "truncated.zip"
        zpath.write_bytes(data[: len(data) // 2])
        result = self.extract(zpath)
        self.assertFalse(result.extracted)
        self.assertIn("손상된 압축파일", result.error)
        self.assertTrue(zpath.is_file())
        self.assertEqual(self.delete_calls, [])

    def test_encrypted_flag_fails_and_preserves_zip(self):
        zpath = build_raw_zip(self.root / "secret.zip", [
            ("top/plain.txt", b"plain", 0),
            ("top/locked.txt", b"secret", archive_extract.ENCRYPTED_FLAG),
        ])
        result = self.extract(zpath)
        self.assertFalse(result.extracted)
        self.assertIn("암호", result.error)
        self.assertIn("locked.txt", result.error)
        self.assertFalse((self.root / "top").exists())      # 아무것도 풀지 않음
        self.assertTrue(zpath.is_file())
        self.assertEqual(self.delete_calls, [])

    def test_bad_crc_mid_extraction_rolls_back_and_preserves_zip(self):
        zpath = build_raw_zip(self.root / "crc.zip", [
            {"name": "top/a.txt", "data": b"first", "flags": 0},
            {"name": "top/b.txt", "data": b"second", "flags": 0, "crc": 0xDEADBEEF},
        ])
        result = self.extract(zpath)
        self.assertFalse(result.extracted)
        self.assertIn("손상된 압축파일", result.error)
        self.assertIn("top/b.txt", result.error)
        self.assertFalse((self.root / "top").exists())       # 첫 파일 · 부분 파일 · 폴더 모두 rollback
        self.assertTrue(zpath.is_file())
        self.assertEqual(self.delete_calls, [])

    def test_bad_zip_error_inside_stem_folder_removes_stem_folder(self):
        zpath = build_raw_zip(self.root / "crc2.zip", [
            {"name": "a.txt", "data": b"ok", "flags": 0},
            {"name": "b.txt", "data": b"bad", "flags": 0, "crc": 1},
        ])
        result = self.extract(zpath)
        self.assertFalse(result.extracted)
        self.assertFalse((self.root / "crc2").exists())
        self.assertTrue(zpath.is_file())


# ------------------------------------------------------------------ 한글 파일명 해제
class KoreanFilenameTest(ArchiveBaseCase):
    def test_cp949_zip_extracts_korean_paths(self):
        folder = self.root / "sub"
        zpath = build_raw_zip(folder / "한글.zip", [
            ("앨범/첫 번째 사진.jpg".encode("cp949"), b"img1", 0),
            ("앨범/두번째.txt".encode("cp949"), b"txt", 0),
        ])
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.destination, folder)
        self.assertEqual((folder / "앨범" / "첫 번째 사진.jpg").read_bytes(), b"img1")
        self.assertEqual((folder / "앨범" / "두번째.txt").read_bytes(), b"txt")
        self.assertFalse(zpath.exists())

    def test_cp949_mixed_top_level_uses_cp949_stem_folder(self):
        folder = self.root / "sub"
        zpath = build_raw_zip(folder / "자료.zip", [
            ("사진.jpg".encode("cp949"), b"img", 0),
            ("문서.txt".encode("cp949"), b"doc", 0),
        ])
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.destination, folder / "자료")
        self.assertEqual((folder / "자료" / "사진.jpg").read_bytes(), b"img")
        self.assertEqual((folder / "자료" / "문서.txt").read_bytes(), b"doc")

    def test_utf8_flagged_korean_zip_extracts(self):
        folder = self.root / "sub"
        zpath = make_zip(folder / "utf8.zip", {"사진모음/가을.jpg": "img".encode("utf-8"),
                                                "사진모음/겨울.jpg": "img2".encode("utf-8")})
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual((folder / "사진모음" / "가을.jpg").read_bytes(), b"img")
        self.assertEqual((folder / "사진모음" / "겨울.jpg").read_bytes(), b"img2")


# ------------------------------------------------------------------ 이름 충돌
class ConflictTest(ArchiveBaseCase):
    def test_existing_files_are_renamed_not_overwritten(self):
        folder = self.root / "sub"
        album = folder / "Album"
        album.mkdir(parents=True)
        (album / "pic.jpg").write_bytes(b"old")
        (album / "pic_1.jpg").write_bytes(b"old1")
        zpath = make_zip(folder / "album.zip", {"Album/pic.jpg": b"new", "Album/fresh.jpg": b"fresh"})
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.renamed, 1)
        self.assertEqual((album / "pic.jpg").read_bytes(), b"old")
        self.assertEqual((album / "pic_1.jpg").read_bytes(), b"old1")
        self.assertEqual((album / "pic_2.jpg").read_bytes(), b"new")
        self.assertEqual((album / "fresh.jpg").read_bytes(), b"fresh")
        self.assertTrue(result.deleted)

    def test_conflict_in_stem_folder_is_renamed(self):
        folder = self.root / "sub"
        dest = folder / "two"
        dest.mkdir(parents=True)
        (dest / "a.txt").write_bytes(b"old")
        zpath = make_zip(folder / "two.zip", {"a.txt": b"new-a", "b.txt": b"new-b"})
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.renamed, 1)
        self.assertEqual((dest / "a.txt").read_bytes(), b"old")
        self.assertEqual((dest / "a_1.txt").read_bytes(), b"new-a")
        self.assertEqual((dest / "b.txt").read_bytes(), b"new-b")

    def test_duplicate_entries_in_one_zip_do_not_overwrite(self):
        folder = self.root / "sub"
        zpath = build_raw_zip(folder / "dup.zip", [
            ("top/a.txt", b"one", 0),
            ("top/a.txt", b"two", 0),
        ])
        result = self.extract(zpath)
        self.assertTrue(result.extracted, result.error)
        self.assertEqual(result.renamed, 1)
        self.assertEqual((folder / "top" / "a.txt").read_bytes(), b"one")
        self.assertEqual((folder / "top" / "a_1.txt").read_bytes(), b"two")

    def test_file_blocking_directory_fails_archive_and_preserves_zip(self):
        folder = self.root / "sub"
        folder.mkdir(parents=True)
        blocker = folder / "Album"
        blocker.write_bytes(b"i am a file")
        zpath = make_zip(folder / "album.zip", {"Album/a.jpg": b"a"})
        result = self.extract(zpath)
        self.assertFalse(result.extracted)
        self.assertIn("이름 충돌", result.error)
        self.assertEqual(blocker.read_bytes(), b"i am a file")
        self.assertTrue(zpath.is_file())
        self.assertEqual(self.delete_calls, [])

    def test_existing_file_with_stem_name_fails_and_preserves_zip(self):
        folder = self.root / "sub"
        folder.mkdir(parents=True)
        blocker = folder / "two"
        blocker.write_bytes(b"file")
        zpath = make_zip(folder / "two.zip", {"a.txt": b"a", "b.txt": b"b"})
        result = self.extract(zpath)
        self.assertFalse(result.extracted)
        self.assertIn("목적 폴더를 만들지 못했습니다", result.error)
        self.assertEqual(blocker.read_bytes(), b"file")
        self.assertTrue(zpath.is_file())

    def test_unique_path_helper(self):
        target = self.tmp / "x.jpg"
        self.assertEqual(archive_extract.unique_path(target), target)
        target.write_bytes(b"1")
        self.assertEqual(archive_extract.unique_path(target), self.tmp / "x_1.jpg")
        (self.tmp / "x_1.jpg").write_bytes(b"2")
        self.assertEqual(archive_extract.unique_path(target), self.tmp / "x_2.jpg")
        noext = self.tmp / "readme"
        noext.write_bytes(b"1")
        self.assertEqual(archive_extract.unique_path(noext), self.tmp / "readme_1")


# ------------------------------------------------------------------ 원본 삭제 조건
class DeletePolicyTest(ArchiveBaseCase):
    def test_default_is_trash_not_permanent(self):
        zpath = make_zip(self.root / "a.zip", {"Top/a.txt": b"a"})
        result = self.extract(zpath)
        self.assertTrue(result.extracted)
        self.assertTrue(result.deleted)
        self.assertEqual(self.delete_calls, [(zpath, False)])

    def test_permanent_flag_is_forwarded(self):
        zpath = make_zip(self.root / "a.zip", {"Top/a.txt": b"a"})
        result = self.extract(zpath, permanent=True)
        self.assertTrue(result.extracted)
        self.assertTrue(result.deleted)
        self.assertEqual(self.delete_calls, [(zpath, True)])

    def test_permanent_delete_really_removes_zip_without_trash(self):
        zpath = make_zip(self.root / "a.zip", {"Top/a.txt": b"a"})
        result = archive_extract.extract_zip(zpath, permanent=True)   # deleter 실제 영구 삭제 경로
        self.assertTrue(result.extracted, result.error)
        self.assertTrue(result.deleted, result.error)
        self.assertFalse(zpath.exists())
        self.assertEqual((self.root / "Top" / "a.txt").read_bytes(), b"a")

    def test_delete_failure_keeps_zip_and_reports(self):
        zpath = make_zip(self.root / "a.zip", {"Top/a.txt": b"a"})
        with mock.patch.object(archive_extract.deleter, "delete_file",
                               side_effect=OSError("휴지통을 쓸 수 없습니다")):
            result = archive_extract.extract_zip(zpath)
        self.assertTrue(result.extracted)
        self.assertFalse(result.deleted)
        self.assertIn("원본 삭제에 실패", result.error)
        self.assertTrue(zpath.is_file())                       # 해제는 됐지만 원본은 남음
        self.assertTrue((self.root / "Top" / "a.txt").is_file())

    def test_delete_failure_in_batch_counts_as_failure(self):
        zpath = make_zip(self.root / "a.zip", {"Top/a.txt": b"a"})
        with mock.patch.object(archive_extract.deleter, "delete_file", side_effect=OSError("사용 중")):
            batch = archive_extract.extract_archives([zpath])
        self.assertEqual(batch.extracted_count, 1)
        self.assertEqual(batch.deleted_count, 0)
        self.assertEqual(batch.failed_count, 1)
        self.assertEqual(archive_extract.format_batch_summary(batch),
                         "해제 성공 1개 · 삭제 0개 · 실패 1개")
        self.assertEqual(batch.failures[0][0], zpath)
        self.assertIn("원본 삭제에 실패", batch.failures[0][1])

    def test_failed_extraction_never_deletes_original(self):
        zpath = self.root / "broken.zip"
        zpath.write_bytes(b"not zip")
        self.extract(zpath)
        self.assertEqual(self.delete_calls, [])
        self.assertTrue(zpath.is_file())


# ------------------------------------------------------------------ 일괄 처리 · 취소
class BatchTest(ArchiveBaseCase):
    def test_batch_mixed_results_summary_and_failures(self):
        ok_zip = make_zip(self.root / "ok.zip", {"Good/a.txt": b"a"})
        bad_zip = self.root / "bad.zip"
        bad_zip.write_bytes(b"not zip")
        slip_zip = build_raw_zip(self.root / "sub" / "slip.zip", [("../evil.txt", b"e", 0)])
        scan = archive_extract.scan_archives(self.root)
        batch = self.extract_batch(scan.archives)
        self.assertEqual(batch.total, 3)
        self.assertEqual(batch.extracted_count, 1)
        self.assertEqual(batch.deleted_count, 1)
        self.assertEqual(batch.failed_count, 2)
        self.assertEqual(archive_extract.format_batch_summary(batch),
                         "해제 성공 1개 · 삭제 1개 · 실패 2개")
        failure_paths = {path for path, _reason in batch.failures}
        self.assertEqual(failure_paths, {bad_zip, slip_zip})
        samples = archive_extract.format_failure_samples(batch)
        self.assertIn("bad.zip", samples)
        self.assertIn("slip.zip", samples)
        self.assertIn("손상된 압축파일", samples)
        self.assertIn("Zip Slip", samples)
        self.assertFalse(ok_zip.exists())
        self.assertTrue(bad_zip.is_file())
        self.assertTrue(slip_zip.is_file())
        self.assertTrue((self.root / "Good" / "a.txt").is_file())
        self.assertFalse((self.root / "evil.txt").exists())

    def test_batch_accepts_plain_paths_and_reports_progress(self):
        z1 = make_zip(self.root / "1.zip", {"A/a.txt": b"a"})
        z2 = make_zip(self.root / "2.zip", {"B/b.txt": b"b"})
        seen = []

        def progress(index, total, path):
            seen.append((index, total, Path(path)))

        batch = self.extract_batch([z1, z2], progress=progress)
        self.assertEqual(seen, [(0, 2, z1), (1, 2, z2)])
        self.assertEqual((batch.extracted_count, batch.deleted_count, batch.failed_count), (2, 2, 0))

    def test_cancel_before_start_stops_everything(self):
        z1 = make_zip(self.root / "1.zip", {"A/a.txt": b"a"})
        event = threading.Event()
        event.set()
        batch = self.extract_batch([z1], cancel=event.is_set)
        self.assertTrue(batch.cancelled)
        self.assertEqual(batch.results, [])
        self.assertEqual(archive_extract.format_batch_summary(batch),
                         "해제 성공 0개 · 삭제 0개 · 실패 0개 (사용자가 취소함)")
        self.assertTrue(z1.is_file())
        self.assertEqual(self.delete_calls, [])

    def test_cancel_during_first_archive_rolls_back_and_keeps_zip(self):
        z1 = make_zip(self.root / "1.zip", {"A/a.txt": b"a"})
        z2 = make_zip(self.root / "2.zip", {"B/b.txt": b"b"})
        event = threading.Event()

        def progress(index, total, path):
            event.set()          # 첫 압축파일을 시작하기 직전에 취소

        batch = self.extract_batch([z1, z2], progress=progress, cancel=event.is_set)
        self.assertTrue(batch.cancelled)
        self.assertEqual(len(batch.results), 1)
        self.assertFalse(batch.results[0].extracted)
        self.assertIn("취소", batch.results[0].error)
        self.assertTrue(z1.is_file())
        self.assertTrue(z2.is_file())
        self.assertFalse((self.root / "A").exists())
        self.assertFalse((self.root / "B").exists())
        self.assertEqual(self.delete_calls, [])

    def test_format_failure_samples_limits(self):
        batch = archive_extract.BatchResult()
        for i in range(12):
            batch.results.append(archive_extract.ExtractResult(archive=Path(f"/hdd/f{i}.zip"), error="사유"))
        lines = archive_extract.format_failure_samples(batch, limit=10).splitlines()
        self.assertEqual(len(lines), 11)
        self.assertIn("… 외 2개", lines[-1])
        self.assertIn("f0.zip: 사유", lines[0])


# ------------------------------------------------------------------ 문구
class FormatTest(unittest.TestCase):
    def test_format_size(self):
        self.assertEqual(archive_extract.format_size(0), "0B")
        self.assertEqual(archive_extract.format_size(1023), "1023B")
        self.assertEqual(archive_extract.format_size(1024), "1KB")
        self.assertEqual(archive_extract.format_size(1536), "2KB")
        self.assertEqual(archive_extract.format_size(1024 ** 2 * 1.5), "1.5MB")
        self.assertEqual(archive_extract.format_size(1024 ** 3), "1.00GB")

    def test_confirm_message_contains_count_size_samples_and_warning(self):
        scan = archive_extract.ArchiveScan(
            archives=[archive_extract.ZipArchive(Path(f"/hdd/sub/a{i}.zip"), 1024) for i in range(25)],
            total_size=25 * 1024)
        message = archive_extract.format_confirm_message("/hdd", scan)
        self.assertIn("압축파일(.zip) 25개 (총 25KB)를 찾았습니다", message)
        self.assertIn("해제에 성공한 압축파일만 삭제합니다", message)
        self.assertIn(f"{Path('/hdd/sub/a0.zip')} (1KB)", message)
        self.assertIn(str(Path(f"/hdd/sub/a{archive_extract.SAMPLE_LIMIT - 1}.zip")), message)
        self.assertNotIn(str(Path("/hdd/sub/a24.zip")), message)
        self.assertIn("… 외 5개", message)
        self.assertIn("휴지통으로 이동", message)
        self.assertNotIn("영구 삭제합니다", message)

    def test_confirm_message_permanent_warning(self):
        scan = archive_extract.ArchiveScan(
            archives=[archive_extract.ZipArchive(Path("/hdd/a.zip"), 10)], total_size=10)
        message = archive_extract.format_confirm_message("/hdd", scan, permanent=True)
        self.assertIn("해제에 성공한 압축파일만 삭제합니다", message)
        self.assertIn("영구 삭제합니다", message)
        self.assertNotIn("휴지통으로 이동", message)

    def test_batch_properties_and_summary_renamed(self):
        batch = archive_extract.BatchResult(results=[
            archive_extract.ExtractResult(archive=Path("/a.zip"), extracted=True, deleted=True, renamed=2),
            archive_extract.ExtractResult(archive=Path("/b.zip"), extracted=False, error="손상된 압축파일입니다"),
        ], total=2)
        self.assertEqual(batch.extracted_count, 1)
        self.assertEqual(batch.deleted_count, 1)
        self.assertEqual(batch.failed_count, 1)
        self.assertEqual(batch.renamed_count, 2)
        self.assertEqual(archive_extract.format_batch_summary(batch), "해제 성공 1개 · 삭제 1개 · 실패 1개")
        ok = archive_extract.ExtractResult(archive=Path("/a.zip"), extracted=True, deleted=True)
        self.assertTrue(ok.ok)
        self.assertFalse(archive_extract.ExtractResult(archive=Path("/a.zip"), extracted=True).ok)


# ------------------------------------------------------------------ GUI
class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


class FakeWidget:
    def __init__(self, *args, **kwargs):
        self.options = dict(kwargs)
        self.packed = {}

    def config(self, **kwargs):
        self.options.update(kwargs)

    def configure(self, **kwargs):
        self.options.update(kwargs)

    def __setitem__(self, key, value):
        self.options[key] = value

    def __getitem__(self, key):
        return self.options.get(key)

    def pack(self, **kwargs):
        self.packed = kwargs


class FakeRoot:
    def __init__(self):
        self.calls = []

    def title(self, *args):
        self.calls.append(("title", args))


def make_app(folder="", permanent=False):
    app = gui.UploaderApp.__new__(gui.UploaderApp)
    app.root = FakeRoot()
    app.busy = False
    app.worker = None
    app.cancel_event = threading.Event()
    app.folder_var = FakeVar(str(folder))
    app.scan_status_var = FakeVar()
    app.scan_bar = FakeWidget()
    app.permanent_var = FakeVar(permanent)
    for name in ("scan_btn", "test_btn", "pair_btn", "save_btn", "folder_btn",
                 "upload_btn", "upload_delete_btn", "delete_btn", "deleted_upload_btn",
                 "deleted_delete_btn", "empty_dirs_btn", "archive_btn", "cancel_btn",
                 "cache_clear_btn", "cache_clear_scan_btn", "update_btn"):
        setattr(app, name, FakeWidget())
    app._post = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    app._start_worker = mock.Mock()
    return app


class ExtractArchivesGuiTest(ArchiveBaseCase):
    def ui(self, app):
        return (
            mock.patch.object(gui.messagebox, "askyesno", return_value=True),
            mock.patch.object(gui.messagebox, "showinfo"),
            mock.patch.object(gui.messagebox, "showwarning"),
            mock.patch.object(gui.messagebox, "showerror"),
        )

    def run_extract(self, app, *, confirm=True):
        with mock.patch.object(gui.messagebox, "askyesno", return_value=confirm) as ask, \
                mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "showwarning") as warn, \
                mock.patch.object(gui.messagebox, "showerror") as error, \
                mock.patch.object(archive_extract.deleter, "delete_file", side_effect=self.fake_delete):
            app.extract_archives()
        return ask, info, warn, error

    def test_missing_folder_warns(self):
        app = make_app("")
        ask, info, warn, _error = self.run_extract(app)
        self.assertFalse(ask.called)
        self.assertTrue(warn.called)
        self.assertIn("먼저 선택해 주세요", warn.call_args[0][1])
        app.folder_var.set(str(self.tmp / "does-not-exist"))
        ask, info, warn, _error = self.run_extract(app)
        self.assertTrue(warn.called)

    def test_no_archives_shows_info(self):
        app = make_app(self.root)
        ask, info, _warn, _error = self.run_extract(app)
        self.assertFalse(ask.called)
        self.assertTrue(info.called)
        self.assertIn("압축파일(.zip)이 없습니다", info.call_args[0][1])
        self.assertEqual(app.scan_status_var.get(), "압축파일이 없습니다.")

    def test_confirm_dialog_shows_count_size_samples_and_warning(self):
        z1 = make_zip(self.root / "sub" / "a.zip", {"Top/a.txt": b"a"})
        z2 = make_zip(self.root / "b.zip", {"Top/b.txt": b"b"})
        app = make_app(self.root)
        ask, info, warn, error = self.run_extract(app, confirm=False)
        self.assertTrue(ask.called)
        self.assertFalse(app._start_worker.called)
        self.assertFalse(info.called)
        message = ask.call_args[0][1]
        total = z1.stat().st_size + z2.stat().st_size
        self.assertIn("압축파일(.zip) 2개", message)
        self.assertIn(archive_extract.format_size(total), message)
        self.assertIn(str(z1), message)
        self.assertIn(str(z2), message)
        self.assertIn("해제에 성공한 압축파일만 삭제합니다", message)
        self.assertIn("휴지통으로 이동", message)
        self.assertEqual(ask.call_args[0][0], "압축 일괄 해제")
        self.assertTrue(z1.is_file())
        self.assertTrue(z2.is_file())

    def test_confirm_runs_worker_synchronously_and_shows_summary(self):
        zpath = make_zip(self.root / "sub" / "a.zip", {"Top/a.txt": b"a"})
        app = make_app(self.root)
        app._start_worker = lambda fn, *args: fn(*args)      # 워커를 같은 스레드에서 실행
        ask, info, warn, error = self.run_extract(app, confirm=True)
        self.assertTrue(ask.called)
        self.assertFalse(warn.called)
        self.assertFalse(error.called)
        self.assertTrue(info.called)
        self.assertIn("해제 성공 1개 · 삭제 1개 · 실패 0개", info.call_args[0][1])
        self.assertEqual(app.scan_status_var.get(), "해제 성공 1개 · 삭제 1개 · 실패 0개")
        self.assertFalse(zpath.exists())
        self.assertEqual((self.root / "sub" / "Top" / "a.txt").read_bytes(), b"a")
        self.assertFalse(app.busy)
        self.assertEqual(app.archive_btn.options.get("state"), "normal")
        self.assertEqual(app.cancel_btn.options.get("state"), "disabled")
        self.assertEqual(app.scan_bar.options.get("value"), 100.0)

    def test_busy_blocks_second_run(self):
        make_zip(self.root / "a.zip", {"Top/a.txt": b"a"})
        app = make_app(self.root)
        app.busy = True
        ask, info, warn, error = self.run_extract(app)
        self.assertFalse(ask.called)
        self.assertFalse(app._start_worker.called)

    def test_permanent_option_is_announced_and_forwarded(self):
        zpath = make_zip(self.root / "a.zip", {"Top/a.txt": b"a"})
        app = make_app(self.root, permanent=True)
        app._start_worker = lambda fn, *args: fn(*args)
        ask, info, _warn, _error = self.run_extract(app)
        self.assertIn("영구 삭제합니다", ask.call_args[0][1])
        self.assertEqual(self.delete_calls, [(zpath, True)])
        self.assertIn("해제 성공 1개 · 삭제 1개 · 실패 0개", info.call_args[0][1])

    def test_failure_warning_lists_filename_and_reason_and_preserves_zip(self):
        bad = self.root / "broken.zip"
        bad.write_bytes(b"not a zip")
        app = make_app(self.root)
        app._start_worker = lambda fn, *args: fn(*args)
        ask, info, warn, error = self.run_extract(app)
        self.assertTrue(ask.called)
        self.assertFalse(info.called)
        self.assertFalse(error.called)
        self.assertTrue(warn.called)
        message = warn.call_args[0][1]
        self.assertIn("해제 성공 0개 · 삭제 0개 · 실패 1개", message)
        self.assertIn("원본은 보존됩니다", message)
        self.assertIn("broken.zip", message)
        self.assertIn("손상된 압축파일", message)
        self.assertTrue(bad.is_file())
        self.assertEqual(app.scan_status_var.get(), "해제 성공 0개 · 삭제 0개 · 실패 1개")

    def test_renamed_files_are_mentioned(self):
        dest = self.root / "sub" / "Top"
        dest.mkdir(parents=True)
        (dest / "a.txt").write_bytes(b"old")
        make_zip(self.root / "sub" / "a.zip", {"Top/a.txt": b"new"})
        app = make_app(self.root)
        app._start_worker = lambda fn, *args: fn(*args)
        ask, info, _warn, _error = self.run_extract(app)
        self.assertTrue(info.called)
        message = info.call_args[0][1]
        self.assertIn("_1, _2", message)
        self.assertIn("1개", message)
        self.assertEqual((dest / "a.txt").read_bytes(), b"old")
        self.assertEqual((dest / "a_1.txt").read_bytes(), b"new")

    def test_cancelled_before_work_reports_cancelled_and_keeps_zip(self):
        zpath = make_zip(self.root / "a.zip", {"Top/a.txt": b"a"})
        app = make_app(self.root)
        app._start_worker = lambda fn, *args: fn(*args)
        app.cancel_event.set()
        ask, info, _warn, _error = self.run_extract(app)
        self.assertTrue(info.called)
        self.assertIn("(사용자가 취소함)", info.call_args[0][1])
        self.assertTrue(zpath.is_file())
        self.assertFalse((self.root / "Top").exists())

    def test_set_busy_disables_and_restores_archive_button(self):
        app = make_app(self.root)
        app._set_busy(True)
        self.assertEqual(app.archive_btn.options.get("state"), "disabled")
        self.assertTrue(app.busy)
        app._set_busy(False)
        self.assertEqual(app.archive_btn.options.get("state"), "normal")
        self.assertFalse(app.busy)


# ------------------------------------------------------------------ GUI 버튼 배선 (헤드리스)
class FakeTkWidget:
    def __init__(self, master=None, **kwargs):
        self.master = master
        self.kwargs = dict(kwargs)
        self.children = []
        if master is not None and hasattr(master, "children"):
            master.children.append(self)

    def __getattr__(self, name):
        def _noop(*args, **kwargs):
            return None
        return _noop

    def __setitem__(self, key, value):
        self.kwargs[key] = value

    def __getitem__(self, key):
        return self.kwargs.get(key)

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()


class FakeTkButton(FakeTkWidget):
    pass


class FakeStyle:
    def configure(self, *args, **kwargs):
        pass


class BuildUiArchiveButtonTest(unittest.TestCase):
    def test_build_ui_creates_archive_button_wired_to_extract_archives(self):
        app = gui.UploaderApp.__new__(gui.UploaderApp)
        app.root = FakeTkWidget()
        app._build_list_tab = lambda parent, info_var, checked_attr, buttons, note: (
            FakeTkWidget(parent), FakeTkWidget(parent))
        app._build_preview_panel = lambda parent: None
        app._refresh_cache_info = lambda: None
        with mock.patch.object(gui.tk, "StringVar", FakeVar), \
                mock.patch.object(gui.tk, "BooleanVar", FakeVar), \
                mock.patch.object(gui.tkfont, "nametofont", lambda *a, **k: FakeTkWidget()), \
                mock.patch.object(gui.ttk, "Style", FakeStyle), \
                mock.patch.object(gui.ttk, "Frame", FakeTkWidget), \
                mock.patch.object(gui.ttk, "LabelFrame", FakeTkWidget), \
                mock.patch.object(gui.ttk, "Label", FakeTkWidget), \
                mock.patch.object(gui.ttk, "Entry", FakeTkWidget), \
                mock.patch.object(gui.ttk, "Combobox", FakeTkWidget), \
                mock.patch.object(gui.ttk, "Checkbutton", FakeTkWidget), \
                mock.patch.object(gui.ttk, "Progressbar", FakeTkWidget), \
                mock.patch.object(gui.ttk, "Notebook", FakeTkWidget), \
                mock.patch.object(gui.ttk, "Button", FakeTkButton):
            app._build_ui()
        buttons = [w for w in app.root.walk() if isinstance(w, FakeTkButton)]
        archive = [b for b in buttons if b.kwargs.get("text") == "📦 압축 일괄 해제"]
        self.assertEqual(len(archive), 1)
        self.assertIs(app.archive_btn, archive[0])
        self.assertEqual(archive[0].kwargs.get("command"), app.extract_archives)
        # 기존 버튼도 그대로 있어야 합니다
        texts = {b.kwargs.get("text") for b in buttons}
        self.assertIn("🧹 빈 폴더 정리", texts)
        self.assertIn("🔍 스캔 시작", texts)
        self.assertIn("✕ 취소", texts)


if __name__ == "__main__":
    unittest.main()
