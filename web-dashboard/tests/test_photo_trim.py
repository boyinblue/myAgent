#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""✂️ 동영상 실제 자르기(용량 확보) 회귀 테스트

- 구간 검증: 음수 · start >= end · 영상 길이 초과 · 숫자 아님 거절, 끝 시각이 길이보다 아주 조금 큰 값은 허용·클램프
- ffmpeg 명령은 인자 리스트만 (셸 없음) — copy 는 -c copy, reencode 는 libx264 + aac (crf 23, preset veryfast)
- 권한: 비로그인 401 · 비관리자 403 admin_required · 동영상이 아니면 400
- copy + replace: 합성 mp4 를 실제로 잘라 크기·길이·sha256·DB 갱신, 원본은 .photo_trash/<…>-trim/ 로 이동하고 photo_trash·photo_history 기록,
  좋아요·메모·제목·태그는 새 내용(sha256)으로 옮겨 지고 taken_at·수정 시각은 그대로
- reencode + replace: 정확한 초 단위로 잘림 (libx264 + aac)
- target=new: 같은 폴더에 …_trim.mp4 로 저장하고 새 사진 행을 만들며 원본은 그대로, 오래된 사진 자동 숨김에 걸려도 원본처럼 보이게
- 실패(ffmpeg 오류·빈 결과·검증 실패) 시 원본·링크·DB 무변경, 임시 파일 정리
- 심볼릭 링크(linked_roots): 실제 대상의 같은 디렉토리에서 작업·대상 파일을 원자적으로 교체·링크 유지·정리함은 linked root 안에
- 중복 실행 방지(409 trim_busy), 스캔이 .trimtmp- 임시 파일을 건너뜀
- dashboard.html: 관리자 화면에 ✂️ 영상 자르기 패널·버튼·함수, 일반 사용자 화면에는 내려가지 않음

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_trim.py' -v
"""

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import users  # noqa: E402
from _login_helper import login_viewer  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _make_mp4(path: Path, seconds=4.0, size="160x120", rate=15):
    """합성 짧은 mp4 (H.264 + AAC, 1초마다 키프레임 — copy 자르기 테스트용)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-v", "error", "-nostats", "-y",
           "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}:duration={seconds}",
           "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", str(rate),
           "-c:a", "aac", "-b:a", "64k", "-shortest", str(path)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    return path


def _sha256(path: Path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class TrimHelpersTest(unittest.TestCase):
    def test_validate_range_rejects_bad_values(self):
        for start, end in ((-1, 2), (2, 2), (3, 2), (0, 11), (9.99, 10), ("a", 2), (0, "2"), (True, 2),
                           (0, float("nan")), (0, float("inf")), (None, 2)):
            rng, err = photos._validate_trim_range(start, end, 10.0)
            self.assertIsNone(rng, (start, end))
            self.assertTrue(err, (start, end))

    def test_validate_range_accepts_and_clamps(self):
        rng, err = photos._validate_trim_range(1.0, 5.5, 10.0)
        self.assertIsNone(err)
        self.assertEqual(rng["start"], 1.0)
        self.assertEqual(rng["end"], 5.5)
        # 반올림·재생 위치 때문에 아주 조금 넘는 끝 시각은 영상 길이로 맞춥니다
        rng, err = photos._validate_trim_range(0, 10.2, 10.0)
        self.assertIsNone(err)
        self.assertEqual(rng["end"], 10.0)
        rng, err = photos._validate_trim_range(0, 10.0, 10.0)
        self.assertIsNone(err)
        self.assertEqual(rng["end"], 10.0)

    def test_ffmpeg_command_uses_argument_list_only(self):
        cmd = photos._trim_ffmpeg_cmd(Path("/tmp/in; rm -rf /.mp4"), Path("/tmp/out.mp4"), 1.0, 2.5, "copy", ".mp4")
        self.assertIsInstance(cmd, list)
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("-c", cmd)
        self.assertIn("copy", cmd)
        self.assertNotIn("libx264", cmd)
        self.assertIn("-ss", cmd)
        self.assertIn("1.000", cmd)
        self.assertIn("1.500", cmd)
        re_cmd = photos._trim_ffmpeg_cmd(Path("/tmp/in.mp4"), Path("/tmp/out.mp4"), 0, 2, "reencode", ".mp4")
        for expected in ("libx264", "aac", "veryfast", "23"):
            self.assertIn(expected, re_cmd)
        self.assertIn("-movflags", re_cmd)
        # 컨테이너가 mp4 계열이 아니면 movflags 를 넣지 않습니다
        self.assertNotIn("-movflags", photos._trim_ffmpeg_cmd(Path("/a.mkv"), Path("/b.mkv"), 0, 1, "copy", ".mkv"))

    def test_scan_skips_trim_temp_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "CLIP.mp4").write_bytes(b"x")
            (root / "CLIP.trimtmp-ab12cd34.mp4").write_bytes(b"x")
            found = [p.name for p, _ in pix.iter_files(root, [], {".mp4"})]
            self.assertEqual(found, ["CLIP.mp4"])

    def test_history_label_registered(self):
        self.assertEqual(pix.PHOTO_HISTORY_LABELS["trimmed"][0], "동영상 자르기")


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg · ffprobe 가 필요합니다")
class PhotoTrimApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_tmp = tempfile.TemporaryDirectory()
        cls.fixture_mp4 = _make_mp4(Path(cls.fixture_tmp.name) / "fixture.mp4", seconds=4.0)
        cls.fixture_bytes = cls.fixture_mp4.read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls.fixture_tmp.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.users_db = self.root / "users.db"
        self.db_path = self.root / "photo_index.db"
        self.media_root = (self.root / "media").resolve()
        self.archive_root = (self.root / "mypassport" / "Videos").resolve()
        self.archive_root.mkdir(parents=True)
        self.rel = "2026/12/CLIP_TRIM.mp4"
        self.src = self.media_root / self.rel
        self.src.parent.mkdir(parents=True)
        self.src.write_bytes(self.fixture_bytes)
        # 수정 시각을 일정하게 고정 (mtime 보존 확인용)
        self.orig_mtime = 1766000000  # 2025-12-18 무렵
        os.utime(self.src, (self.orig_mtime, self.orig_mtime))
        self.orig_sha = _sha256(self.src)
        self.orig_size = self.src.stat().st_size
        self.taken_at = "2020-08-23T21:20:41"

        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        self.photo_id = conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, mime_type, media_type, duration, video_codec, "
            "width, height, taken_at, first_indexed_at) VALUES (?, ?, 'MP4', 'video/mp4', 'video', 4.0, 'h264', "
            "160, 120, ?, ?)",
            (self.orig_sha, self.orig_size, self.taken_at, pix.now_iso())).lastrowid
        self.file_id = conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, size_bytes, modified_at, missing) "
            "VALUES (?, 1, ?, ?, '.mp4', ?, ?, 0)",
            (self.photo_id, self.rel, "CLIP_TRIM.mp4", self.orig_size,
             pix.datetime.fromtimestamp(self.orig_mtime, pix.timezone.utc).isoformat(timespec="seconds"))).lastrowid
        conn.execute("INSERT INTO photo_flags (sha256, liked, note, user_title, rotation) VALUES (?, 1, '메모', '제목', 0)",
                     (self.orig_sha,))
        conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '여행', 'user')", (self.orig_sha,))
        # 동영상이 아닌 사진 한 장 (거절 테스트용)
        self.image_sha = hashlib.sha256(b"not-a-video").hexdigest()
        self.image_id = conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
            "VALUES (?, 10, 'PNG', 'image', ?, ?)", (self.image_sha, self.taken_at, pix.now_iso())).lastrowid
        conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) "
                     "VALUES (?, 1, '2026/12/PHOTO.png', 'PHOTO.png', 0)", (self.image_id,))
        conn.commit()
        conn.close()

        p = mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1", "USERS_DB_PATH": str(self.users_db)})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pix, "THUMB_DIR", self.root / "thumbs")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pix, "VIDEO_COMPAT_DIR", self.root / "video_compat")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(photos, "PHOTO_VOICE_ROOT", self.root / "voice")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(photos, "_media_root",
                              side_effect=lambda cfg, row, fresh=False: self.media_root
                              if (row["name"] if "name" in row.keys() else None) == "SSD" else None)
        p.start()
        self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        self.admin = users.create_user("boss", "boss-pw-123", role="admin", db_path=self.users_db)
        self.viewer = users.create_user("viewer", "viewer-pw-123", role="user", db_path=self.users_db)

    def _cfg(self):
        return {"media": [{"name": "SSD", "path": str(self.media_root)}], "db_path": self.db_path,
                "extensions": set(pix.DEFAULT_EXTENSIONS), "linked_roots": [str(self.archive_root)]}

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, self._cfg()

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss" if on else "tester"
            if on:
                sess["role"] = "admin"
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
            else:
                sess.pop("role", None)
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def trim(self, **body):
        payload = {"start_sec": body.pop("start_sec", 1.0), "end_sec": body.pop("end_sec", 3.0)}
        payload.update(body)
        return self.call("post", f"/api/photos/{self.photo_id}/trim", json=payload)

    def db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def temp_files_left(self):
        return [p for p in self.root.rglob("*") if photos.TRIM_TEMP_MARK in p.name]

    # ---- 권한 ----

    def test_unauthenticated_is_401(self):
        resp = self.trim()
        self.assertEqual(resp.status_code, 401, resp.get_data(as_text=True)[:200])
        self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

    def test_non_admin_is_403(self):
        login_viewer(self.client)
        self.make_admin(False)
        resp = self.trim()
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        self.assertEqual(self.src.read_bytes(), self.fixture_bytes)

    # ---- 입력 검증 ----

    def test_rejects_bad_parameters_without_touching_file(self):
        self.make_admin()
        cases = [
            {"start_sec": -1, "end_sec": 2},
            {"start_sec": 2, "end_sec": 2},
            {"start_sec": 3, "end_sec": 2},
            {"start_sec": 0, "end_sec": 99},
            {"start_sec": "abc", "end_sec": 2},
            {"start_sec": 0, "end_sec": 2, "mode": "nope"},
            {"start_sec": 0, "end_sec": 2, "target": "nope"},
            {"start_sec": 0, "end_sec": 2, "mode": "reencode"},   # mp4 는 가능하지만 아래 별도 확인
        ]
        for body in cases[:-1]:
            payload = dict(body)
            resp = self.call("post", f"/api/photos/{self.photo_id}/trim", json=payload)
            self.assertEqual(resp.status_code, 400, (body, resp.get_data(as_text=True)[:200]))
        # 동영상이 아니면 거절
        resp = self.call("post", f"/api/photos/{self.image_id}/trim", json={"start_sec": 0, "end_sec": 1})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual((resp.get_json() or {}).get("code"), "not_video")
        # 잘못된 본문(객체 아님)도 400
        resp = self.call("post", f"/api/photos/{self.photo_id}/trim", json=[1, 2])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.src.read_bytes(), self.fixture_bytes)
        self.assertFalse((self.media_root / pix.TRASH_DIR).exists())
        self.assertEqual(self.temp_files_left(), [])

    def test_busy_photo_is_409(self):
        self.make_admin()
        with photos._trim_lock:
            photos._trim_busy.add(self.photo_id)
        try:
            resp = self.trim()
            self.assertEqual(resp.status_code, 409)
            self.assertEqual((resp.get_json() or {}).get("code"), "trim_busy")
        finally:
            with photos._trim_lock:
                photos._trim_busy.discard(self.photo_id)

    # ---- copy + replace ----

    def test_copy_replace_moves_original_to_trash_and_updates_db(self):
        self.make_admin()
        resp = self.trim(start_sec=1.0, end_sec=3.0, mode="copy", target="replace")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["photo_id"], self.photo_id)
        self.assertEqual(data["mode"], "copy")
        self.assertEqual(data["target"], "replace")
        self.assertEqual(data["old_size"], self.orig_size)
        self.assertEqual(data["new_size"], self.src.stat().st_size)
        self.assertEqual(data["saved_bytes"], self.orig_size - data["new_size"])
        self.assertLess(data["new_size"], self.orig_size)
        self.assertGreater(data["saved_bytes"], 0)
        self.assertTrue(1.2 <= data["new_duration"] <= 3.4, data["new_duration"])
        self.assertEqual(data["start_sec"], 1.0)
        self.assertEqual(data["end_sec"], 3.0)

        # 원본은 정리함(.photo_trash/<YYYYMMDD-HHMMSS-trim>/...) 으로 그대로 보관
        trash_rel = data["trash_rel_path"]
        self.assertTrue(trash_rel.startswith(f"{pix.TRASH_DIR}/"), trash_rel)
        self.assertTrue(trash_rel.split("/")[1].endswith("-trim"), trash_rel)
        trash_file = self.media_root / trash_rel
        self.assertTrue(trash_file.is_file())
        self.assertEqual(_sha256(trash_file), self.orig_sha)
        self.assertEqual(trash_file.stat().st_size, self.orig_size)

        # 새 파일은 원래 자리에 원자적으로 배치, 수정 시각·taken_at 유지
        new_sha = _sha256(self.src)
        self.assertNotEqual(new_sha, self.orig_sha)
        self.assertEqual(int(self.src.stat().st_mtime), self.orig_mtime)
        self.assertEqual(self.temp_files_left(), [])

        conn = self.db()
        try:
            p = conn.execute("SELECT * FROM photos WHERE id = ?", (self.photo_id,)).fetchone()
            self.assertEqual(p["sha256"], new_sha)
            self.assertEqual(p["size_bytes"], data["new_size"])
            self.assertAlmostEqual(p["duration"], data["new_duration"], places=2)
            self.assertEqual(p["taken_at"], self.taken_at)
            self.assertEqual(p["media_type"], "video")
            f = conn.execute("SELECT * FROM photo_files WHERE id = ?", (self.file_id,)).fetchone()
            self.assertEqual(f["photo_id"], self.photo_id)
            self.assertEqual(f["size_bytes"], data["new_size"])
            self.assertEqual(f["missing"], 0)
            # 좋아요·메모·제목·태그는 새 내용(sha256)으로 따라옵니다
            fl = conn.execute("SELECT * FROM photo_flags WHERE sha256 = ?", (new_sha,)).fetchone()
            self.assertIsNotNone(fl)
            self.assertEqual(fl["liked"], 1)
            self.assertEqual(fl["note"], "메모")
            self.assertEqual(fl["user_title"], "제목")
            self.assertIsNone(conn.execute("SELECT 1 FROM photo_flags WHERE sha256 = ?", (self.orig_sha,)).fetchone())
            self.assertEqual(conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ?", (new_sha,)).fetchone()[0], "여행")
            # 정리함 기록
            t = conn.execute("SELECT * FROM photo_trash WHERE batch = ?", (data["trash_batch"],)).fetchone()
            self.assertEqual(t["reason"], "trim")
            self.assertEqual(t["sha256"], self.orig_sha)
            self.assertEqual(t["photo_id"], self.photo_id)
            self.assertEqual(t["rel_path"], self.rel)
            self.assertEqual(t["trash_rel_path"], trash_rel)
            self.assertEqual(t["size_bytes"], self.orig_size)
            self.assertEqual(t["kept_photo_id"], self.photo_id)
            self.assertIsNone(t["restored_at"])
            self.assertIsNone(t["purged_at"])
            # 이력
            ev = conn.execute("SELECT * FROM photo_history WHERE photo_id = ? AND event_type = 'trimmed'",
                              (self.photo_id,)).fetchone()
            self.assertIsNotNone(ev)
            self.assertIn("원본 교체", ev["detail"])
            self.assertEqual(ev["sha256"], new_sha)
        finally:
            conn.close()

        # 정리함 목록에서도 보입니다 (연결된 매체 + 정리함 파일 경로)
        self.make_admin()
        lst = self.call("get", "/api/photos/trash/files")
        self.assertEqual(lst.status_code, 200)
        items = lst.get_json()["items"]
        self.assertTrue(any(it["id"] == t["id"] and it["media_type"] == "video" for it in items))

    def test_replace_detail_does_not_mark_live_file_as_in_trash(self):
        """원본 교체 자르기 뒤 살아 있는 새 파일(missing=0)은 trim 백업 행 때문에 '(휴지통에 있음)'이 아닙니다."""
        self.make_admin()
        resp = self.trim(start_sec=1.0, end_sec=3.0, mode="copy", target="replace")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        detail = self.call("get", f"/api/photos/{self.photo_id}")
        self.assertEqual(detail.status_code, 200, detail.get_data(as_text=True)[:300])
        d = detail.get_json()
        f = next(it for it in d["files"] if it["id"] == self.file_id)
        self.assertEqual(f["missing"], 0)
        self.assertFalse(f["in_trash"])
        self.assertFalse(d["disconnected"])
        self.assertEqual(d["missing_file_count"], 0)
        miss = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual((miss["missing_files_count"], miss["in_trash_count"], miss["orphan_photos_count"]),
                         (0, 0, 0))

    # ---- reencode + replace ----

    def test_reencode_replace_is_accurate_and_keeps_codec(self):
        self.make_admin()
        resp = self.trim(start_sec=1.5, end_sec=2.5, mode="reencode", target="replace")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["mode"], "reencode")
        self.assertTrue(0.8 <= data["new_duration"] <= 1.3, data["new_duration"])
        self.assertEqual(data["trash_rel_path"].split("/")[1].endswith("-trim"), True)
        self.assertTrue((self.media_root / data["trash_rel_path"]).is_file())
        conn = self.db()
        try:
            p = conn.execute("SELECT * FROM photos WHERE id = ?", (self.photo_id,)).fetchone()
            self.assertEqual(p["video_codec"], "h264")
            self.assertAlmostEqual(p["duration"], data["new_duration"], places=2)
            self.assertEqual(p["sha256"], _sha256(self.src))
            self.assertEqual(p["size_bytes"], self.src.stat().st_size)
        finally:
            conn.close()

    # ---- target=new ----

    def test_new_target_creates_new_photo_and_keeps_original(self):
        self.make_admin()
        resp = self.trim(start_sec=0.0, end_sec=2.0, mode="copy", target="new")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["target"], "new")
        self.assertEqual(data["old_photo_id"], self.photo_id)
        self.assertNotEqual(data["photo_id"], self.photo_id)
        self.assertEqual(data["new_rel_path"], "2026/12/CLIP_TRIM_trim.mp4")
        new_path = self.media_root / data["new_rel_path"]
        self.assertTrue(new_path.is_file())
        self.assertEqual(self.src.read_bytes(), self.fixture_bytes)   # 원본 그대로
        self.assertFalse((self.media_root / pix.TRASH_DIR).exists())  # new 는 휴지통을 쓰지 않음
        conn = self.db()
        try:
            old = conn.execute("SELECT * FROM photos WHERE id = ?", (self.photo_id,)).fetchone()
            self.assertEqual(old["sha256"], self.orig_sha)
            self.assertEqual(old["size_bytes"], self.orig_size)
            new = conn.execute("SELECT * FROM photos WHERE id = ?", (data["photo_id"],)).fetchone()
            self.assertEqual(new["sha256"], _sha256(new_path))
            self.assertEqual(new["size_bytes"], new_path.stat().st_size)
            self.assertEqual(new["media_type"], "video")
            self.assertEqual(new["taken_at"], self.taken_at)
            nf = conn.execute("SELECT * FROM photo_files WHERE photo_id = ?", (data["photo_id"],)).fetchone()
            self.assertEqual(nf["rel_path"], "2026/12/CLIP_TRIM_trim.mp4")
            self.assertEqual(nf["missing"], 0)
            # 표시·태그도 원본에서 복사
            fl = conn.execute("SELECT * FROM photo_flags WHERE sha256 = ?", (new["sha256"],)).fetchone()
            self.assertIsNotNone(fl)
            self.assertEqual(fl["liked"], 1)
            self.assertEqual(fl["note"], "메모")
            self.assertEqual(conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ?",
                                          (new["sha256"],)).fetchone()[0], "여행")
            # 이력이 원본·새 파일 양쪽에 남음
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM photo_history WHERE photo_id = ? AND event_type = 'trimmed'",
                (data["photo_id"],)).fetchone())
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM photo_history WHERE photo_id = ? AND event_type = 'trimmed'",
                (self.photo_id,)).fetchone())
        finally:
            conn.close()

    def test_new_target_second_trim_gets_unique_name(self):
        self.make_admin()
        r1 = self.trim(start_sec=0.0, end_sec=2.0, mode="copy", target="new")
        self.assertEqual(r1.status_code, 200, r1.get_data(as_text=True)[:300])
        r2 = self.trim(start_sec=0.0, end_sec=1.0, mode="copy", target="new")
        self.assertEqual(r2.status_code, 200, r2.get_data(as_text=True)[:300])
        self.assertEqual(r1.get_json()["new_rel_path"], "2026/12/CLIP_TRIM_trim.mp4")
        self.assertEqual(r2.get_json()["new_rel_path"], "2026/12/CLIP_TRIM_trim2.mp4")

    def test_new_target_old_video_not_auto_hidden_when_original_visible(self):
        # 2015년 이전 동영상은 새 내용으로 인덱싱될 때 자동 숨김 대상이 되지만, 원본이 보였으면 그대로 보여야 합니다
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE photos SET taken_at = '2014-05-01T10:00:00' WHERE id = ?", (self.photo_id,))
        conn.execute("DELETE FROM photo_flags WHERE sha256 = ?", (self.orig_sha,))
        conn.commit()
        conn.close()
        self._cfg_extra = {"hide_until_year": 2015}
        orig_cfg = self._cfg

        def cfg2():
            c = orig_cfg()
            c.update(self._cfg_extra)
            return c

        with mock.patch.object(photos, "_db", side_effect=lambda: (pix.connect(self.db_path), cfg2())):
            self.make_admin()
            resp = self.trim(start_sec=0.0, end_sec=2.0, mode="copy", target="new")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        new_id = resp.get_json()["photo_id"]
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            new = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (new_id,)).fetchone()
            fl = conn.execute("SELECT hidden FROM photo_flags WHERE sha256 = ?", (new["sha256"],)).fetchone()
            self.assertTrue(fl is None or not fl["hidden"])
        finally:
            conn.close()

    # ---- 실패 시 원본 무변경 ----

    def _fake_ffmpeg(self, fail):
        """ffprobe(진짜)는 그대로 두고 ffmpeg 호출만 fail(cmd) 로 바꾸는 subprocess.run 대역."""
        real_run = subprocess.run

        def fake_run(cmd, **kw):
            if str(cmd[0]).endswith("ffmpeg"):
                return fail(cmd)
            return real_run(cmd, **kw)

        return fake_run

    def test_ffmpeg_error_leaves_original_unchanged(self):
        self.make_admin()
        fake = subprocess.CompletedProcess(["ffmpeg"], 1, b"", b"boom")
        with mock.patch.object(photos.subprocess, "run", side_effect=self._fake_ffmpeg(lambda cmd: fake)):
            resp = self.trim()
        self.assertEqual(resp.status_code, 422)
        self.assertEqual((resp.get_json() or {}).get("code"), "ffmpeg_failed")
        self.assertEqual(self.src.read_bytes(), self.fixture_bytes)
        self.assertFalse((self.media_root / pix.TRASH_DIR).exists())
        self.assertEqual(self.temp_files_left(), [])
        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT sha256 FROM photos WHERE id = ?", (self.photo_id,)).fetchone()[0],
                             self.orig_sha)
        finally:
            conn.close()

    def test_invalid_output_leaves_original_unchanged(self):
        self.make_admin()

        def fail(cmd):
            Path(cmd[-1]).write_bytes(b"not a video")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with mock.patch.object(photos.subprocess, "run", side_effect=self._fake_ffmpeg(fail)):
            resp = self.trim()
        self.assertEqual(resp.status_code, 422)
        self.assertEqual((resp.get_json() or {}).get("code"), "verify_failed")
        self.assertEqual(self.src.read_bytes(), self.fixture_bytes)
        self.assertFalse((self.media_root / pix.TRASH_DIR).exists())
        self.assertEqual(self.temp_files_left(), [])

    def test_timeout_leaves_original_unchanged(self):
        self.make_admin()

        def fail(cmd):
            raise subprocess.TimeoutExpired(cmd, 1)

        with mock.patch.object(photos.subprocess, "run", side_effect=self._fake_ffmpeg(fail)):
            resp = self.trim()
        self.assertEqual(resp.status_code, 504)
        self.assertEqual(self.src.read_bytes(), self.fixture_bytes)

    # ---- 심볼릭 링크(linked_roots) ----

    def test_symlink_replace_edits_target_and_trashes_inside_linked_root(self):
        # 매체 안의 링크가 가리키는 실제 대상(linked_roots) 파일을 바꾸고 링크는 그대로 둡니다
        target = self.archive_root / "Pictures" / "LINKED.mp4"
        target.parent.mkdir(parents=True)
        target.write_bytes(self.fixture_bytes)
        os.utime(target, (self.orig_mtime, self.orig_mtime))
        link_rel = "2026/12/LINKED.mp4"
        link_path = self.media_root / link_rel
        os.symlink(target, link_path)
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE photo_files SET rel_path = ?, file_name = 'LINKED.mp4', id = id WHERE photo_id = ?",
                     (link_rel, self.photo_id))
        conn.execute("UPDATE photos SET sha256 = ?, size_bytes = ? WHERE id = ?",
                     (_sha256(target), target.stat().st_size, self.photo_id))
        conn.execute("UPDATE photo_flags SET sha256 = ? WHERE sha256 = ?", (_sha256(target), self.orig_sha))
        conn.execute("UPDATE photo_tags SET sha256 = ? WHERE sha256 = ?", (_sha256(target), self.orig_sha))
        conn.commit()
        conn.close()
        old_sha = _sha256(target)
        old_size = target.stat().st_size

        self.make_admin()
        resp = self.call("post", f"/api/photos/{self.photo_id}/trim",
                         json={"start_sec": 1.0, "end_sec": 3.0, "mode": "copy", "target": "replace"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        # 링크는 그대로 심볼릭 링크이고 대상 파일이 새 내용으로 바뀌었습니다
        self.assertTrue(link_path.is_symlink())
        self.assertEqual(link_path.resolve(), target.resolve())
        self.assertNotEqual(_sha256(target), old_sha)
        self.assertLess(target.stat().st_size, old_size)
        self.assertEqual(int(target.stat().st_mtime), self.orig_mtime)
        # 정리함은 linked root 안에 (다른 디스크로 복사하지 않음)
        trash_rel = data["trash_rel_path"]
        self.assertTrue(trash_rel.startswith(f"{pix.TRASH_DIR}/"), trash_rel)
        trash_file = self.archive_root / trash_rel
        self.assertTrue(trash_file.is_file())
        self.assertEqual(_sha256(trash_file), old_sha)
        self.assertFalse((self.media_root / pix.TRASH_DIR).exists())
        self.assertEqual(self.temp_files_left(), [])
        # DB 갱신
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            p = conn.execute("SELECT * FROM photos WHERE id = ?", (self.photo_id,)).fetchone()
            self.assertEqual(p["sha256"], _sha256(target))
            self.assertEqual(p["size_bytes"], target.stat().st_size)
            f = conn.execute("SELECT * FROM photo_files WHERE photo_id = ? AND rel_path = ?",
                             (self.photo_id, link_rel)).fetchone()
            self.assertEqual(f["size_bytes"], target.stat().st_size)
            fl = conn.execute("SELECT * FROM photo_flags WHERE sha256 = ?", (p["sha256"],)).fetchone()
            self.assertIsNotNone(fl)
            self.assertEqual(fl["liked"], 1)
        finally:
            conn.close()
        # 정리함 파일 보기(재생·다운로드)는 linked root 정리함도 찾습니다
        lst = self.call("get", "/api/photos/trash/files")
        items = lst.get_json()["items"]
        mine = [it for it in items if it.get("rel_path", "").startswith("2026/12/LINKED")]
        self.assertTrue(mine, items)
        resp = self.call("get", f"/api/photos/trash/{mine[0]['id']}/file")
        try:
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.mimetype, "video/mp4")
        finally:
            resp.close()

    # ---- 템플릿 ----

    def test_template_has_video_trim_ui_for_admin_only(self):
        for needle in ('id="videoTrimModal"', "openVideoTrim(", "submitVideoTrim(", "잘라서 저장", "자르는 중...",
                       "현재 위치 → 시작", "현재 위치 → 끝", "고속 무손실", "정확한 초 단위",
                       "원본 교체 (기존 원본은 휴지통 보관)", "새 파일로 저장", "영상 자르기", "/trim"):
            self.assertIn(needle, TEMPLATE, needle)

        def render(is_admin):
            with dashboard_app.app.test_request_context("/dashboard"):
                from flask import render_template, session
                session["authenticated"] = True
                session["username"] = "boss" if is_admin else "viewer"
                session["display_name"] = "관리자" if is_admin else "일반 사용자"
                session["role"] = "admin" if is_admin else "user"
                session["admin_authenticated"] = bool(is_admin)
                return render_template(
                    "dashboard.html", server_git={},
                    current_user={"username": session["username"], "display_name": session["display_name"],
                                  "role": session["role"]},
                    is_admin_user=is_admin)

        admin_html = render(True)
        viewer_html = render(False)
        self.assertIn('id="videoTrimModal"', admin_html)
        self.assertIn("function submitVideoTrim", admin_html)
        self.assertNotIn('id="videoTrimModal"', viewer_html)
        self.assertNotIn("function submitVideoTrim", viewer_html)
        self.assertNotIn("const videoTrimState", viewer_html)


if __name__ == "__main__":
    unittest.main()
