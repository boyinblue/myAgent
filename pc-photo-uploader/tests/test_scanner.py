#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MyAgent 사진 업로더(PC 앱) 로직 테스트 — tkinter GUI 없이 순수 로직만 시험합니다.

  - 재귀 스캔(확장자 대소문자 무시 · 숨김/휴지통/시스템 폴더 제외 · 취소)
  - sha256 계산과 읽기 오류 처리
  - mock 서버(check-hashes 배치 · 업로드 헤더/본문 · 페어링 코드 교환 · 오류 처리) 응답 매핑
  - 삭제 전 안전 검증(분류·서버 확인 목록·폴더 밖·심볼릭 링크·내용 변경·없는 파일)
  - 휴지통 이동 / 영구 삭제 경로, 로컬 설정 파일 저장/읽기

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p test_scanner.py -v
"""

import hashlib
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_client  # noqa: E402
import deleter  # noqa: E402
import scanner  # noqa: E402
import settings_store  # noqa: E402


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ScannerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.scan_root = self.root / "hdd"
        self.scan_root.mkdir()

    def put(self, rel, data=b"data"):
        path = self.scan_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    # ---- 1. 재귀 스캔 ----
    def test_scan_folder_recursive_skips_non_media_hidden_and_system_dirs(self):
        self.put("a.jpg", b"a")
        self.put("sub/b.HEIC", b"bb")
        self.put("sub/deep/c.mp4", b"ccc")
        self.put("sub/deep/notes.txt", b"not media")
        self.put(".hidden_photo.jpg", b"hidden")
        self.put("sub/._b.HEIC", b"appledouble")
        self.put("$RECYCLE.BIN/x.jpg", b"recycle")
        self.put("System Volume Information/v.jpg", b"sys")
        self.put(".photo_trash/t.jpg", b"trash")
        self.put(".incoming/i.jpg", b"incoming")
        self.put("sub/.Trashes/q.jpg", b"trashes")
        files = scanner.scan_folder(self.scan_root)
        names = sorted(f.name for f in files)
        self.assertEqual(names, ["a.jpg", "b.HEIC", "c.mp4"])
        for f in files:
            self.assertEqual(f.root, self.scan_root)
            self.assertEqual(f.sha256, None)
            self.assertEqual(f.category, scanner.CATEGORY_PENDING)
        by_name = {f.name: f for f in files}
        self.assertEqual(by_name["c.mp4"].size, 3)
        self.assertEqual(by_name["b.HEIC"].extension, ".heic")
        # rel_path() 는 표시용 OS 기본 구분자 경로(Windows 는 \) — OS 무관하게 비교
        self.assertEqual(by_name["c.mp4"].rel_path(), os.path.join("sub", "deep", "c.mp4"))

    def test_scan_folder_cancel_raises(self):
        self.put("a.jpg")
        with self.assertRaises(scanner.CancelledError):
            scanner.scan_folder(self.scan_root, cancel=lambda: True)

    def test_scan_folder_empty(self):
        self.assertEqual(scanner.scan_folder(self.scan_root), [])

    # ---- 2. sha256 ----
    def test_hash_files_sets_sha256_and_reports_unreadable(self):
        good = self.put("good.jpg", b"good photo")
        gone = self.put("gone.jpg", b"gone photo")
        files = scanner.scan_folder(self.scan_root)
        gone.unlink()   # 스캔 뒤 사라진 파일
        scanner.hash_files(files)
        by_name = {f.name: f for f in files}
        self.assertEqual(by_name["good.jpg"].sha256, sha(b"good photo"))
        self.assertIsNone(by_name["good.jpg"].error)
        self.assertIsNone(by_name["gone.jpg"].sha256)
        self.assertIn("읽지 못함", by_name["gone.jpg"].error)
        scanner.classify_files(files, uploaded_hashes=set(), deleted_hashes=set())
        self.assertEqual(by_name["good.jpg"].category, scanner.CATEGORY_UPLOAD)
        self.assertEqual(by_name["gone.jpg"].category, scanner.CATEGORY_ERROR)

    def test_sha256_file_matches_hashlib(self):
        path = self.root / "blob.bin"
        data = os.urandom(300_000)
        path.write_bytes(data)
        self.assertEqual(scanner.sha256_file(path, chunk_size=4096), hashlib.sha256(data).hexdigest())

    def test_hash_files_cancel_raises(self):
        self.put("a.jpg")
        files = scanner.scan_folder(self.scan_root)
        with self.assertRaises(scanner.CancelledError):
            scanner.hash_files(files, cancel=lambda: True)

    # ---- 3. 분류 규칙 ----
    def test_classify_files_three_categories_and_priority(self):
        up, can_del, trashed, both = (sha(b"up"), sha(b"del"), sha(b"trash"), sha(b"both"))
        files = [
            scanner.ScannedFile(path=Path("u.jpg"), size=1, mtime=0, extension=".jpg", sha256=up),
            scanner.ScannedFile(path=Path("d.jpg"), size=1, mtime=0, extension=".jpg", sha256=can_del),
            scanner.ScannedFile(path=Path("t.jpg"), size=1, mtime=0, extension=".jpg", sha256=trashed),
            scanner.ScannedFile(path=Path("b.jpg"), size=1, mtime=0, extension=".jpg", sha256=both),
            scanner.ScannedFile(path=Path("e.jpg"), size=1, mtime=0, extension=".jpg", sha256=None, error="읽지 못함"),
        ]
        scanner.classify_files(files, uploaded_hashes=[can_del, both], deleted_hashes=[trashed, both])
        got = [f.category for f in files]
        # 서버 정리함(deleted)이 먼저 — uploaded 와 겹쳐도 재업로드 금지 쪽으로 봅니다
        self.assertEqual(got, [scanner.CATEGORY_UPLOAD, scanner.CATEGORY_DELETE, scanner.CATEGORY_DELETED,
                               scanner.CATEGORY_DELETED, scanner.CATEGORY_ERROR])
        groups = scanner.split_by_category(files)
        self.assertEqual(len(groups[scanner.CATEGORY_UPLOAD]), 1)
        self.assertEqual(len(groups[scanner.CATEGORY_DELETE]), 1)
        self.assertEqual(len(groups[scanner.CATEGORY_DELETED]), 2)
        self.assertEqual(len(groups[scanner.CATEGORY_ERROR]), 1)

    # ---- 4. 삭제 전 안전 검증 ----
    def item(self, path, digest, category=scanner.CATEGORY_DELETE, root=None):
        return scanner.ScannedFile(path=path, size=path.stat().st_size if path.exists() else 0,
                                   mtime=0, extension=".jpg", root=root or self.scan_root,
                                   sha256=digest, category=category)

    def test_validate_ok(self):
        path = self.put("ok.jpg", b"safe photo")
        digest = sha(b"safe photo")
        ok, reason = scanner.validate_before_delete(self.item(path, digest), uploaded_hashes=[digest])
        self.assertTrue(ok, reason)
        self.assertEqual(reason, "")

    def test_validate_rejects_non_delete_category(self):
        path = self.put("u.jpg", b"upload me")
        digest = sha(b"upload me")
        ok, reason = scanner.validate_before_delete(
            self.item(path, digest, scanner.CATEGORY_UPLOAD), uploaded_hashes=[digest])
        self.assertFalse(ok)
        self.assertIn("아닙니다", reason)

    def test_validate_rejects_hash_not_confirmed_by_server(self):
        path = self.put("x.jpg", b"not confirmed")
        ok, reason = scanner.validate_before_delete(self.item(path, sha(b"not confirmed")), uploaded_hashes=[])
        self.assertFalse(ok)
        self.assertIn("확인 목록", reason)

    def test_validate_rejects_changed_content(self):
        path = self.put("chg.jpg", b"before")
        digest = sha(b"before")
        path.write_bytes(b"after!")   # 스캔 뒤 내용이 바뀜
        ok, reason = scanner.validate_before_delete(self.item(path, digest), uploaded_hashes=[digest])
        self.assertFalse(ok)
        self.assertIn("바뀌었", reason)

    def test_validate_rejects_missing_file(self):
        path = self.put("gone.jpg", b"gone")
        digest = sha(b"gone")
        path.unlink()
        ok, reason = scanner.validate_before_delete(self.item(path, digest), uploaded_hashes=[digest])
        self.assertFalse(ok)
        self.assertIn("없습니다", reason)

    def test_validate_rejects_outside_root(self):
        outside = self.root / "outside.jpg"
        outside.write_bytes(b"outside photo")
        digest = sha(b"outside photo")
        ok, reason = scanner.validate_before_delete(self.item(outside, digest), uploaded_hashes=[digest])
        self.assertFalse(ok)
        self.assertIn("밖", reason)

    def test_validate_rejects_symlink(self):
        target = self.put("target.jpg", b"target photo")
        link = self.scan_root / "link.jpg"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("이 환경에서는 심볼릭 링크를 만들 수 없습니다")
        digest = sha(b"target photo")
        ok, reason = scanner.validate_before_delete(self.item(link, digest), uploaded_hashes=[digest])
        self.assertFalse(ok)
        self.assertIn("심볼릭", reason)


class ApiClientTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.received = []
        self.server.responder = lambda method, path, headers, body: (200, {})
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()

    def client(self, token="test-token-0123456789"):
        return api_client.UploaderClient(self.base, token, verify_tls=True, timeout=5)

    def test_normalize_base_url(self):
        self.assertEqual(api_client.normalize_base_url("boyinblue.duckdns.org/"), "https://boyinblue.duckdns.org")
        self.assertEqual(api_client.normalize_base_url("https://10.42.0.1/"), "https://10.42.0.1")
        with self.assertRaises(api_client.ApiError):
            api_client.normalize_base_url("")
        with self.assertRaises(api_client.ApiError):
            api_client.normalize_base_url("ftp://example.com")

    def test_ping_sends_bearer_token(self):
        self.server.responder = lambda m, p, h, b: (200, {"ok": True, "storage_ready": True, "server_time": "2026-12-24T19:00:00"})
        data = self.client().ping()
        self.assertTrue(data["storage_ready"])
        req = self.server.received[0]
        self.assertEqual(req["method"], "GET")
        self.assertEqual(req["path"], "/api/phone/ping")
        self.assertEqual(req["headers"].get("Authorization"), "Bearer test-token-0123456789")

    def test_ping_401_raises_api_error(self):
        self.server.responder = lambda m, p, h, b: (401, {"error": "토큰이 맞지 않습니다"})
        with self.assertRaises(api_client.ApiError) as ctx:
            self.client().ping()
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("토큰", str(ctx.exception))

    def test_check_hashes_sends_batches_and_maps_uploaded_deleted(self):
        hashes = [sha(f"h-{i}".encode()) for i in range(7)]
        uploaded_set, deleted_set = {hashes[0], hashes[3], hashes[6]}, {hashes[1]}

        def responder(method, path, headers, body):
            self.assertEqual(path, "/api/phone/check-hashes")
            hs = json.loads(body.decode())["hashes"]
            return 200, {"uploaded": [h for h in hs if h in uploaded_set],
                         "deleted": [h for h in hs if h in deleted_set]}

        self.server.responder = responder
        progress = []
        up, de = self.client().check_hashes(hashes + [hashes[0]], batch_size=3,
                                            progress=lambda d, t: progress.append((d, t)))
        self.assertEqual(set(up), uploaded_set)
        self.assertEqual(set(de), deleted_set)
        # 중복 제거 후 7개 → 3+3+1 = 3 요청, 각 요청은 1,000개 이하
        sizes = [len(json.loads(r["body"].decode())["hashes"]) for r in self.server.received]
        self.assertEqual(sizes, [3, 3, 1])
        self.assertEqual(progress[-1], (3, 3))
        for req in self.server.received:
            self.assertEqual(req["headers"].get("Authorization"), "Bearer test-token-0123456789")
            self.assertEqual(set(json.loads(req["body"].decode())), {"hashes"})

    def test_check_hashes_empty_or_invalid_does_not_call_server(self):
        up, de = self.client().check_hashes([])
        self.assertEqual((up, de), ([], []))
        self.assertEqual(self.server.received, [])

    def test_check_hashes_batch_size_is_capped_at_1000(self):
        hashes = [sha(f"cap-{i}".encode()) for i in range(1001)]
        self.server.responder = lambda m, p, h, b: (200, {"uploaded": [], "deleted": []})
        self.client().check_hashes(hashes, batch_size=5000)
        sizes = [len(json.loads(r["body"].decode())["hashes"]) for r in self.server.received]
        self.assertEqual(sizes, [1000, 1])

    def test_check_hashes_cancel(self):
        self.server.responder = lambda m, p, h, b: (200, {"uploaded": [], "deleted": []})
        with self.assertRaises(api_client.CancelledError):
            self.client().check_hashes([sha(b"a"), sha(b"b")], batch_size=1, cancel=lambda: True)
        self.assertEqual(self.server.received, [])

    def test_upload_file_sends_headers_and_body_with_progress(self):
        data = b"photo-bytes-" * 1000
        path = self.dir / "IMG_0001.JPG"
        path.write_bytes(data)
        digest = sha(data)
        self.server.responder = lambda m, p, h, b: (200, {"status": "saved", "sha256": digest, "path": "iPhone/26년도/202612/IMG_0001.JPG"})
        progress = []
        result = self.client().upload_file(path, sha256=digest, size=len(data), file_name="IMG 0001 한글.JPG",
                                           created_at="2026-12-24T10:00:00+09:00",
                                           progress=lambda sent, total: progress.append((sent, total)))
        self.assertEqual(result["status"], "saved")
        req = self.server.received[0]
        self.assertEqual(req["method"], "PUT")
        self.assertEqual(req["path"], "/api/phone/upload")
        self.assertEqual(req["body"], data)
        headers = {k.lower(): v for k, v in req["headers"].items()}
        self.assertEqual(headers["authorization"], "Bearer test-token-0123456789")
        self.assertEqual(headers["x-device-id"], "pc-uploader")
        self.assertEqual(headers["x-asset-id"], digest)
        self.assertEqual(headers["x-content-sha256"], digest)
        self.assertEqual(headers["x-file-name"], quote("IMG 0001 한글.JPG"))
        self.assertEqual(headers["x-created-at"], "2026-12-24T10:00:00+09:00")
        self.assertEqual(headers["content-length"], str(len(data)))
        self.assertEqual(progress[-1], (len(data), len(data)))

    def test_upload_file_error_raises(self):
        path = self.dir / "a.jpg"
        path.write_bytes(b"x")
        self.server.responder = lambda m, p, h, b: (503, {"error": "저장 매체를 쓸 수 없습니다 — SSD: 없음"})
        with self.assertRaises(api_client.ApiError) as ctx:
            self.client().upload_file(path, sha256=sha(b"x"))
        self.assertEqual(ctx.exception.status, 503)
        self.assertIn("저장 매체", str(ctx.exception))

    def test_exchange_pairing_code_without_auth(self):
        self.server.responder = lambda m, p, h, b: (200, {"ok": True, "token": "device-token-xyz-0123456789",
                                                           "lan_url": "https://192.168.0.21",
                                                           "external_url": "https://boyinblue.duckdns.org"})
        data = self.client(token="").exchange_pairing_code("  pair-code-1234567890abcdef  ")
        self.assertEqual(data["token"], "device-token-xyz-0123456789")
        req = self.server.received[0]
        self.assertEqual(req["path"], "/api/phone/pairing/exchange")
        self.assertNotIn("Authorization", req["headers"])
        self.assertEqual(json.loads(req["body"].decode()), {"code": "pair-code-1234567890abcdef"})

    def test_exchange_pairing_code_expired_410(self):
        self.server.responder = lambda m, p, h, b: (410, {"error": "만료되었거나 이미 사용한 QR 코드입니다."})
        with self.assertRaises(api_client.ApiError) as ctx:
            self.client(token="").exchange_pairing_code("code-1234567890abcdef")
        self.assertEqual(ctx.exception.status, 410)


class DeleterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_delete_permanently_removes_file(self):
        path = self.root / "a.jpg"
        path.write_bytes(b"bye")
        deleter.delete_file(path, permanent=True)
        self.assertFalse(path.exists())

    def test_trash_on_linux_uses_send2trash(self):
        if os.name == "nt":
            self.skipTest("Windows 에서는 SHFileOperationW 경로를 씁니다")
        path = self.root / "b.jpg"
        path.write_bytes(b"trash me")
        calls = []
        fake = types.SimpleNamespace(send2trash=lambda p: calls.append(p))
        with mock.patch.dict(sys.modules, {"send2trash": fake}):
            deleter.delete_file(path, permanent=False)
        self.assertEqual(calls, [str(path)])
        self.assertTrue(path.exists())   # 가짜 휴지통은 지우지 않음

    def test_trash_without_send2trash_raises_clean_error(self):
        if os.name == "nt":
            self.skipTest("Windows 경로")
        path = self.root / "c.jpg"
        path.write_bytes(b"no trash")
        with mock.patch.dict(sys.modules, {"send2trash": None}):
            with self.assertRaises(OSError):
                deleter.delete_file(path, permanent=False)
        self.assertTrue(path.exists())

    def test_windows_path_calls_shell_operation_with_allowundo(self):
        path = self.root / "d.jpg"
        path.write_bytes(b"win")
        # deleter 모듈의 os 참조만 바꿉니다 (pathlib 의 os.name 은 그대로 두어야 Path 가 정상 동작)
        with mock.patch.object(deleter, "_windows_move_to_trash") as win, \
                mock.patch.object(deleter, "os", types.SimpleNamespace(name="nt")):
            deleter.move_to_trash(path)
        win.assert_called_once_with(path)

    def test_delete_rejects_non_file_or_symlink(self):
        folder = self.root / "folder"
        folder.mkdir()
        with self.assertRaises(OSError):
            deleter.delete_file(folder, permanent=True)
        target = self.root / "real.jpg"
        target.write_bytes(b"real")
        link = self.root / "link.jpg"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("심볼릭 링크 불가")
        with self.assertRaises(OSError):
            deleter.delete_file(link, permanent=True)


class SettingsStoreTest(unittest.TestCase):
    def test_load_missing_file_returns_defaults(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = settings_store.load_settings(Path(tmp.name) / "none.json")
        self.assertEqual(data["server_url"], api_client.DEFAULT_SERVER_URL)
        self.assertEqual(data["token"], "")
        self.assertTrue(data["verify_tls"])
        self.assertEqual(data["last_folder"], "")

    def test_save_and_load_roundtrip(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "sub" / "config.json"
        settings = {"server_url": "https://10.42.0.1", "token": "secret-token-0123456789",
                    "verify_tls": False, "last_folder": "E:\\photos"}
        saved = settings_store.save_settings(settings, path)
        self.assertEqual(saved, path)
        data = settings_store.load_settings(path)
        self.assertEqual(data, settings)
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):   # 테스트 출력 조용히
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        headers = {k: v for k, v in self.headers.items()}
        self.server.received.append({"method": self.command, "path": self.path, "headers": headers, "body": body})
        status, payload = self.server.responder(self.command, self.path, headers, body)
        raw = payload if isinstance(payload, (bytes, bytearray)) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle


if __name__ == "__main__":
    unittest.main()
