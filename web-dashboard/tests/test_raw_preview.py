#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📷 RAW 내장 미리보기 지원·짝 JPG 자동 생성 회귀 테스트

- tools/raw_preview.py: TIFF/IFD 구조(ARW 등)에서 해상도가 가장 큰 내장 JPEG(PreviewImage)을 뽑고
  EXIF(촬영일·카메라·방향·노출)를 되넣습니다. JPEG strip(DNG/NEF 스타일)도 읽습니다. 미리보기가 없으면 RawPreviewError.
- tools/photo_index.py analyze_image: RAW 는 같은 폴더의 짝 JPG(대소문자 무시 .jpg/.jpeg)를 쓰고,
  없으면 내장 미리보기로 `{stem}.jpg` 를 자동 생성합니다. 원본 RAW 는 수정하지 않습니다.
  이미 짝 JPG 가 있으면 덮어쓰지 않습니다. 추출 성공 시 error(RAW 파일: 해시만 저장…)를 남기지 않고,
  실패하면 'RAW 파일: …' error 를 남깁니다.
- scan_medium/index_file: 예전 버전에서 'RAW 파일: 해시만 저장' 오류로만 남은 RAW 행은
  크기·수정시각이 그대로여도 짝 JPG/내장 미리보기로 다시 해석해 error 를 지웁니다 (촬영일·카메라·해상도·pHash 채움).
- reprocess-raw: 오류로 남은 RAW 를 다시 해석하고, 새로 만든 짝 JPG 도 일반 사진처럼 인덱싱합니다.
- web-dashboard/photos.py /api/photos/<id>/image: RAW 사진의 썸네일·상세 미리보기가 200 image/jpeg 로 나오고,
  짝 JPG 가 있으면 그 JPG 를 사용합니다. 민감·숨김 권한 검사는 그대로 유지됩니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_raw_preview.py' -v
"""

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import raw_preview as rp  # noqa: E402

DT = "2010:12:03 21:35:58"
LEGACY_ERROR = "RAW 파일: 해시만 저장 (이미지 해석 미지원)"


# ---------------------------------------------------------------- 합성 RAW(TIFF) 만들기

def _jpeg_bytes(size=(320, 240), color=(200, 40, 30)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _pack_tiff(ifds, blobs, nexts):
    """ifds: [[(tag, typ, count, value_bytes | ('ifd', idx) | ('blob', name)), ...], ...]"""
    offsets, pos = [], 8
    for entries in ifds:
        offsets.append(pos)
        pos += 2 + 12 * len(entries) + 4
    extra = bytearray()
    blob_offsets = {}
    for _name, blob in blobs.items():
        blob_offsets[_name] = pos + len(extra)
        extra.extend(blob)
        if len(blob) % 2:
            extra.append(0)
    rows_all = []
    for entries in ifds:
        rows = []
        for tag, typ, count, val in entries:
            if isinstance(val, tuple):
                rows.append((tag, typ, count, val, None))
            elif len(val) > 4:
                off = pos + len(extra)
                extra.extend(val)
                if len(val) % 2:
                    extra.append(0)
                rows.append((tag, typ, count, val, off))
            else:
                rows.append((tag, typ, count, val, None))
        rows_all.append(rows)
    out = bytearray(b"II*\x00" + struct.pack("<I", offsets[0]))
    for i, rows in enumerate(rows_all):
        out.extend(struct.pack("<H", len(rows)))
        for tag, typ, count, val, off in rows:
            if isinstance(val, tuple):
                val = struct.pack("<I", offsets[val[1]] if val[0] == "ifd" else blob_offsets[val[1]])
                off = None
            out.extend(struct.pack("<HHI", tag, typ, count))
            if off is not None:
                out.extend(struct.pack("<I", off))
            else:
                out.extend(val.ljust(4, b"\x00")[:4])
        nxt = nexts[i]
        out.extend(struct.pack("<I", offsets[nxt] if nxt is not None else 0))
    out.extend(extra)
    return bytes(out)


def make_raw_bytes(*, preview_size=(320, 240), preview_color=(200, 40, 30),
                   thumb_color=(20, 200, 40), orientation=1, dt=DT,
                   with_preview=True, with_thumb=True, with_exif=True, strip_style=False):
    preview = _jpeg_bytes(preview_size, preview_color)
    thumb = _jpeg_bytes((80, 60), thumb_color)
    blobs = {}
    ifd0 = [
        (0x010E, 2, 10, b"SYNTH RAW\x00"),
        (0x010F, 2, 6, b"SONY \x00"),
        (0x0110, 2, 10, b"DSLR-A350\x00"),
        (0x0112, 3, 1, struct.pack("<H", orientation)),
        (0x0132, 2, len(dt) + 1, dt.encode("ascii") + b"\x00"),
    ]
    exif = [
        (0x9003, 2, len(dt) + 1, dt.encode("ascii") + b"\x00"),
        (0x8827, 3, 1, struct.pack("<H", 400)),
        (0x829D, 5, 1, struct.pack("<II", 4, 1)),
        (0x829A, 5, 1, struct.pack("<II", 1, 125)),
        (0x920A, 5, 1, struct.pack("<II", 55, 1)),
    ]
    if with_preview:
        blobs["preview"] = preview
        if strip_style:
            ifd0 += [
                (0x0103, 3, 1, struct.pack("<H", 7)),
                (0x0111, 4, 1, ("blob", "preview")),
                (0x0117, 4, 1, struct.pack("<I", len(preview))),
            ]
        else:
            ifd0 += [
                (0x0201, 4, 1, ("blob", "preview")),
                (0x0202, 4, 1, struct.pack("<I", len(preview))),
            ]
    ifd1 = []
    if with_thumb:
        blobs["thumb"] = thumb
        ifd1 = [
            (0x0201, 4, 1, ("blob", "thumb")),
            (0x0202, 4, 1, struct.pack("<I", len(thumb))),
        ]
    if with_exif:
        ifd0.append((0x8769, 4, 1, ("ifd", 1)))
    else:
        exif = [(0x0100, 3, 1, struct.pack("<H", 1))]   # 내용 없는 자리표시 IFD (연결 안 함)
    ifds = [ifd0, exif] + ([ifd1] if ifd1 else [])
    nexts = [2 if ifd1 else None, None] + ([None] if ifd1 else [])
    return _pack_tiff(ifds, blobs, nexts)


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write_raw(self, name="SYNTH01.ARW", **kw):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(make_raw_bytes(**kw))
        return path


# ---------------------------------------------------------------- 1. 내장 미리보기 추출

class RawPreviewExtractionTest(_TmpCase):
    def test_extracts_largest_embedded_preview_and_keeps_exif(self):
        raw = self.write_raw(preview_size=(320, 240), preview_color=(200, 40, 30))
        info = rp.probe_preview(raw)
        self.assertEqual((info["width"], info["height"]), (320, 240))   # 80x60 썸네일보다 큰 미리보기
        blob = rp.extract_preview_jpeg(raw, with_exif=True)
        self.assertEqual(blob[:3], b"\xff\xd8\xff")
        with Image.open(io.BytesIO(blob)) as im:
            self.assertEqual(im.size, (320, 240))
            exif = im.getexif()
            self.assertEqual(exif.get(0x0110), "DSLR-A350")
            self.assertEqual(exif.get(0x010F).strip(), "SONY")
            self.assertEqual(exif.get(0x0112), 1)
            exif_ifd = exif.get_ifd(0x8769)
            self.assertEqual(exif_ifd.get(0x9003), DT)
            self.assertEqual(exif_ifd.get(0x8827), 400)
        with Image.open(io.BytesIO(blob)) as im:   # 끝까지 디코딩되는 JPEG
            im.load()

    def test_orientation_preserved_in_extracted_exif(self):
        raw = self.write_raw(orientation=6)
        blob = rp.extract_preview_jpeg(raw)
        with Image.open(io.BytesIO(blob)) as im:
            self.assertEqual(im.getexif().get(0x0112), 6)

    def test_strip_style_jpeg_preview(self):
        raw = self.write_raw("SYNTH01.CR2", strip_style=True, preview_size=(400, 300))
        blob = rp.extract_preview_jpeg(raw)
        with Image.open(io.BytesIO(blob)) as im:
            self.assertEqual(im.size, (400, 300))

    def test_raw_without_preview_raises(self):
        raw = self.write_raw("EMPTY.ARW", with_preview=False, with_thumb=False)
        with self.assertRaises(rp.RawPreviewError):
            rp.extract_preview_jpeg(raw)

    def test_find_paired_jpeg_is_case_insensitive(self):
        raw = self.write_raw("MixedName.ArW")
        jpg = self.root / "mixedname.JPEG"
        Image.new("RGB", (40, 30), (1, 2, 3)).save(jpg, "JPEG")
        self.assertEqual(rp.find_paired_jpeg(raw), jpg)
        self.assertIsNone(rp.find_paired_jpeg(self.write_raw("Other.ARW")))


# ---------------------------------------------------------------- 2. 짝 JPG 자동 생성 규칙

class PairedJpegRuleTest(_TmpCase):
    def test_analyze_raw_creates_paired_jpg_and_no_error(self):
        raw = self.write_raw(preview_size=(320, 240))
        before = raw.read_bytes()
        os.utime(raw, (1291438806, 1291438806))   # 2010-12-04T07:40:06+09:00 무렵
        pair = self.root / "SYNTH01.jpg"
        self.assertFalse(pair.exists())
        meta = pix.analyze_image(raw, ".arw")
        self.assertIsNone(meta.get("error"))
        self.assertEqual(meta["format"], "ARW")
        self.assertEqual((meta["width"], meta["height"]), (320, 240))
        self.assertEqual(meta["taken_at"], "2010-12-03T21:35:58")
        self.assertEqual(meta["camera_model"], "DSLR-A350")
        self.assertEqual(meta["iso"], 400)
        self.assertTrue(meta["phash"])
        self.assertTrue(pair.is_file())
        with Image.open(pair) as im:
            self.assertEqual(im.size, (320, 240))
            self.assertEqual(im.getexif().get_ifd(0x8769).get(0x9003), DT)
        self.assertEqual(raw.read_bytes(), before)   # 원본 RAW 는 그대로
        self.assertAlmostEqual(pair.stat().st_mtime, raw.stat().st_mtime, delta=1)

    def test_existing_paired_jpg_is_not_overwritten(self):
        raw = self.write_raw("PAIR.ARW")   # 내장 미리보기 320x240
        existing = self.root / "PAIR.JPG"   # 이미 있는 짝 JPG (다른 그림 120x90)
        Image.new("RGB", (120, 90), (10, 120, 220)).save(existing, "JPEG")
        before_bytes = existing.read_bytes()
        meta = pix.analyze_image(raw, ".arw")
        self.assertIsNone(meta.get("error"))
        self.assertEqual(existing.read_bytes(), before_bytes)      # 덮어쓰지 않음
        self.assertFalse((self.root / "PAIR.jpg").exists())        # 새 .jpg 도 만들지 않음
        self.assertEqual((meta["width"], meta["height"]), (120, 90))   # 기존 짝 JPG 에서 분석
        self.assertEqual(meta["format"], "ARW")

    def test_raw_without_embedded_preview_reports_error_and_creates_nothing(self):
        raw = self.write_raw("BAD.ARW", with_preview=False, with_thumb=False)
        meta = pix.analyze_image(raw, ".arw")
        self.assertTrue((meta.get("error") or "").startswith("RAW 파일"))
        self.assertFalse((self.root / "BAD.jpg").exists())

    def test_make_thumbnail_reads_raw_without_pair_without_writing_one(self):
        raw = self.write_raw("THUMB.ARW")
        dest = self.root / "out" / "thumb.jpg"
        pix.make_thumbnail(raw, dest, "s", 0)
        with Image.open(dest) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertLessEqual(max(im.size), 320)
        self.assertFalse((self.root / "THUMB.jpg").exists())   # 썸네일용 읽기는 짝 JPG 를 만들지 않음

    def test_open_image_for_read_uses_paired_jpg_first(self):
        raw = self.write_raw("OPEN.ARW")
        blue = self.root / "OPEN.JPG"
        Image.new("RGB", (60, 40), (0, 0, 255)).save(blue, "JPEG")
        with pix.open_image_for_read(raw) as im:
            self.assertEqual(im.size, (60, 40))
            r, g, b = im.convert("RGB").getpixel((0, 0))
            self.assertGreater(b, 200)
            self.assertLess(r, 30)


# ---------------------------------------------------------------- 3. 스캔·재처리·DB

class RawScanAndReprocessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.db_path), "fill_exif_dates": False,
                "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
            },
        }), encoding="utf-8")
        p = mock.patch.object(pix, "CONFIG_PATH", self.config)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.cfg = pix.load_config()
        self.m = self.cfg["media"][0]

    def put_raw(self, rel="Pictures/2010/DSC0001.ARW", **kw):
        path = self.media / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(make_raw_bytes(**kw))
        return path

    def scan(self):
        with contextlib.redirect_stdout(io.StringIO()):
            pix.scan_medium(self.conn, self.m, self.cfg)

    def photos(self):
        return self.conn.execute("SELECT id, format, width, height, error, taken_at, phash FROM photos ORDER BY id").fetchall()

    def test_scan_generates_pair_and_indexes_raw_without_error(self):
        raw = self.put_raw("Pictures/2010/DSC0100.ARW")
        raw_before = raw.read_bytes()
        self.scan()
        rows = self.photos()
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["error"])
        self.assertEqual(rows[0]["format"], "ARW")
        self.assertEqual((rows[0]["width"], rows[0]["height"]), (320, 240))
        self.assertEqual(rows[0]["taken_at"], "2010-12-03T21:35:58")
        self.assertTrue(rows[0]["phash"])
        pair = self.media / "Pictures/2010/DSC0100.jpg"
        self.assertTrue(pair.is_file())
        self.assertEqual(raw.read_bytes(), raw_before)
        # 다음 스캔에서 새로 만든 짝 JPG 는 일반 사진으로 함께 인덱싱됨
        self.scan()
        self.assertEqual(len(self.photos()), 2)

    def test_scan_reanalyzes_legacy_raw_error_row_without_pair(self):
        raw = self.put_raw("Pictures/2010/DSC0200.ARW")
        digest = hashlib.sha256(raw.read_bytes()).hexdigest()
        st = raw.stat()
        mtime = pix.datetime.fromtimestamp(st.st_mtime, pix.timezone.utc).isoformat(timespec="seconds")
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, taken_at, error, first_indexed_at, analyzed_at) "
            "VALUES (?, ?, '2010-12-03', ?, ?, ?)", (digest, st.st_size, LEGACY_ERROR, pix.now_iso(), pix.now_iso())).lastrowid
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, size_bytes, modified_at, missing) "
            "VALUES (?, 1, 'Pictures/2010/DSC0200.ARW', 'DSC0200.ARW', '.arw', ?, ?, 0)", (pid, st.st_size, mtime))
        self.conn.execute("INSERT INTO media (id, name, last_mount_path) VALUES (1, 'TestMedia', ?)", (str(self.media),))
        self.conn.commit()
        self.scan()
        row = self.conn.execute("SELECT format, width, height, error, taken_at, camera_model, phash FROM photos WHERE id = ?", (pid,)).fetchone()
        self.assertIsNone(row["error"])
        self.assertEqual(row["format"], "ARW")
        self.assertEqual((row["width"], row["height"]), (320, 240))
        self.assertEqual(row["taken_at"], "2010-12-03T21:35:58")
        self.assertEqual(row["camera_model"], "DSLR-A350")
        self.assertTrue(row["phash"])
        self.assertTrue((self.media / "Pictures/2010/DSC0200.jpg").is_file())

    def test_reprocess_raw_clears_errors_creates_and_indexes_pair(self):
        # A: 짝 JPG 가 이미 있는 ARW (덮어쓰면 안 됨)
        raw_a = self.put_raw("Pictures/2010/PAIRED.ARW", preview_color=(190, 30, 30))
        pair_a = raw_a.with_name("PAIRED.JPG")
        Image.new("RGB", (100, 70), (5, 60, 200)).save(pair_a, "JPEG")
        pair_a_bytes = pair_a.read_bytes()
        # B: 짝 JPG 가 없는 단독 ARW
        raw_b = self.put_raw("Pictures/2010/ALONE.ARW", preview_color=(30, 190, 30))
        raw_b_bytes = raw_b.read_bytes()
        self.conn.execute("INSERT INTO media (id, name, last_mount_path) VALUES (1, 'TestMedia', ?)", (str(self.media),))
        for raw, pid in ((raw_a, 11), (raw_b, 12)):
            st = raw.stat()
            digest = hashlib.sha256(raw.read_bytes()).hexdigest()
            mtime = pix.datetime.fromtimestamp(st.st_mtime, pix.timezone.utc).isoformat(timespec="seconds")
            self.conn.execute(
                "INSERT INTO photos (id, sha256, size_bytes, taken_at, error, first_indexed_at, analyzed_at) "
                "VALUES (?, ?, ?, '2010-12-03', ?, ?, ?)", (pid, digest, st.st_size, LEGACY_ERROR, pix.now_iso(), pix.now_iso()))
            self.conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, size_bytes, modified_at, missing) "
                "VALUES (?, 1, ?, ?, ?, ?, ?, 0)", (pid, str(raw.relative_to(self.media)), raw.name, raw.suffix.lower(), st.st_size, mtime))
        self.conn.commit()
        with contextlib.redirect_stdout(io.StringIO()):
            done = pix.cmd_reprocess_raw(self.conn, self.cfg)
        self.assertEqual(done, 2)
        rows = {r["rel_path"]: r for r in self.conn.execute(
            """SELECT f.rel_path, p.id, p.format, p.width, p.height, p.error, p.taken_at
               FROM photo_files f JOIN photos p ON p.id = f.photo_id ORDER BY p.id""")}
        self.assertIsNone(rows["Pictures/2010/PAIRED.ARW"]["error"])
        self.assertEqual((rows["Pictures/2010/PAIRED.ARW"]["width"], rows["Pictures/2010/PAIRED.ARW"]["height"]), (100, 70))
        self.assertEqual(rows["Pictures/2010/PAIRED.ARW"]["format"], "ARW")
        self.assertIsNone(rows["Pictures/2010/ALONE.ARW"]["error"])
        self.assertEqual(rows["Pictures/2010/ALONE.ARW"]["format"], "ARW")
        self.assertEqual((rows["Pictures/2010/ALONE.ARW"]["width"], rows["Pictures/2010/ALONE.ARW"]["height"]), (320, 240))
        # 쌍둥이 규칙: 기존 짝 JPG 는 그대로, 단독 ARW 는 .jpg 생성, 생성된 JPG 는 바로 인덱싱
        self.assertEqual(pair_a.read_bytes(), pair_a_bytes)
        self.assertFalse((raw_a.with_suffix(".jpg")).exists())
        created = raw_b.with_suffix(".jpg")
        self.assertTrue(created.is_file())
        self.assertEqual(raw_b.read_bytes(), raw_b_bytes)
        self.assertIn("Pictures/2010/ALONE.ARW", rows)
        self.assertIn("Pictures/2010/ALONE.jpg", rows)
        self.assertIsNone(rows["Pictures/2010/ALONE.jpg"]["error"])
        self.assertEqual(rows["Pictures/2010/ALONE.jpg"]["width"], 320)
        # 두 번째 실행은 할 일이 없음
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pix.cmd_reprocess_raw(self.conn, self.cfg), 0)


# ---------------------------------------------------------------- 4. 대시보드 썸네일 서빙 (photos.py)

class RawThumbnailApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.db_path), "fill_exif_dates": False,
                "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
            },
        }), encoding="utf-8")
        p = mock.patch.object(pix, "CONFIG_PATH", self.config)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pix, "THUMB_DIR", self.root / "thumbs")
        p.start()
        self.addCleanup(p.stop)
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, last_mount_path) VALUES (1, 'TestMedia', ?)", (str(self.media),))
        conn.commit()
        conn.close()
        photos._mount_cache.clear()
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        old_prop = dashboard_app.app.config.get("PROPAGATE_EXCEPTIONS")
        self.addCleanup(dashboard_app.app.config.__setitem__, "PROPAGATE_EXCEPTIONS", old_prop)
        dashboard_app.app.config["PROPAGATE_EXCEPTIONS"] = False

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def assert_ok(self, resp):
        self.assertEqual(resp.status_code, 200, f"status={resp.status_code} body={resp.get_data()[:200]!r}")

    def index_raw(self, name, *, paired_color=None, **kw):
        cfg = pix.load_config()
        m = cfg["media"][0]
        path = self.media / "Pictures" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(make_raw_bytes(**kw))
        if paired_color is not None:
            Image.new("RGB", (120, 90), paired_color).save(path.with_suffix(".JPG"), "JPEG")
        conn = pix.connect(self.db_path)
        try:
            pid = pix.index_file_retry(conn, cfg, m, self.media, 1, path, prev=None)
            conn.commit()
            return pid, path
        finally:
            conn.close()

    def make_admin(self, on=True, sensitive=False):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)
            if sensitive:
                sess["sensitive_until"] = time.time() + 600
            else:
                sess.pop("sensitive_until", None)

    def test_raw_thumbnail_and_large_preview_served_as_jpeg(self):
        pid, raw = self.index_raw("DSC0300.ARW", preview_color=(200, 30, 30))
        for size in ("s", "l"):
            resp = self.call("get", f"/api/photos/{pid}/image?size={size}")
            self.assert_ok(resp)
            self.assertEqual(resp.mimetype, "image/jpeg")
            with Image.open(io.BytesIO(resp.data)) as im:
                self.assertEqual(im.format, "JPEG")
                self.assertLessEqual(max(im.size), pix.THUMB_SIZES[size])
        # 짝 JPG 가 없던 RAW 로 짝 JPG 가 생성됨
        self.assertTrue(raw.with_suffix(".jpg").is_file())

    def test_raw_thumbnail_prefers_existing_paired_jpg(self):
        # 내장 미리보기는 빨강, 인덱싱 전부터 있던 짝 JPG 는 파랑 → 썸네일은 짝 JPG(파랑)를 써야 함
        pid, raw = self.index_raw("DSC0301.ARW", preview_color=(220, 20, 20), paired_color=(0, 0, 255))
        resp = self.call("get", f"/api/photos/{pid}/image?size=s")
        self.assert_ok(resp)
        with Image.open(io.BytesIO(resp.data)) as im:
            im = im.convert("RGB")
            r, g, b = im.getpixel((im.width // 2, im.height // 2))
            self.assertGreater(b, r + 60)   # 짝 JPG(파랑)를 사용
        self.assertFalse(raw.with_suffix(".jpg").exists())   # 기존 .JPG 가 있으니 새로 만들지 않음

    def test_sensitive_raw_thumbnail_still_restricted(self):
        pid, _raw = self.index_raw("DSC0302.ARW")
        conn = pix.connect(self.db_path)
        try:
            sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
            pix.mark_sensitive(conn, [sha])
            conn.commit()
        finally:
            conn.close()
        self.make_admin(False)
        resp = self.call("get", f"/api/photos/{pid}/image?size=s")
        self.assertEqual(resp.status_code, 404)
        self.make_admin(True, sensitive=True)
        resp = self.call("get", f"/api/photos/{pid}/image?size=s&show_sensitive=1")
        self.assert_ok(resp)
        self.assertEqual(resp.mimetype, "image/jpeg")


if __name__ == "__main__":
    unittest.main()
