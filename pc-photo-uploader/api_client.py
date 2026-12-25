# -*- coding: utf-8 -*-
"""myAgent 서버 연결 — 기기 토큰(Bearer)으로 ping · sha256 대조(check-hashes) · 파일 업로드 · 페어링 코드 교환.

GUI(tkinter)와 분리된 순수 로직이라 테스트에서 mock HTTP 서버로 그대로 시험합니다.
기기 토큰은 화면·로그·저장소(리포지토리)에 하드코딩하지 않고, 사용자가 입력한 로컬 설정 파일에만 저장합니다.
"""

from __future__ import annotations

import http.client
import json
import ssl
from pathlib import Path
from urllib.parse import quote, urlparse

DEFAULT_SERVER_URL = "https://boyinblue.duckdns.org"
LAN_SERVER_URL = "https://10.42.0.1"
CHECK_BATCH_MAX = 1000          # 서버(/api/phone/check-hashes)의 한 요청 최대 개수
DEFAULT_BATCH_SIZE = 500        # PC 앱이 한 번에 보내는 개수
CHUNK_SIZE = 1 << 20            # 1MB
DEVICE_ID = "pc-uploader"
DEVICE_NAME = "MyAgentUploader"
FORCE_UPLOAD_HEADER = "X-Force-Upload"   # '1' — 서버 정리함(photo_trash)에서 지운 사진도 다시 저장 (Yes 확인 뒤에만)


class ApiError(Exception):
    """서버 오류·연결 실패. status 는 HTTP 상태 코드(연결 실패면 None)."""

    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


class CancelledError(Exception):
    """사용자가 취소했습니다."""


def normalize_base_url(url: str) -> str:
    """'boyinblue.duckdns.org' → 'https://boyinblue.duckdns.org'. 주소가 아니면 ApiError."""
    text = str(url or "").strip().rstrip("/")
    if not text:
        raise ApiError("서버 주소를 입력해 주세요.")
    if "://" not in text:
        text = "https://" + text
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ApiError("서버 주소 형식이 올바르지 않습니다. 예: https://boyinblue.duckdns.org")
    return f"{parsed.scheme}://{parsed.netloc}"


def make_ssl_context(verify_tls: bool = True) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not verify_tls:
        # https://10.42.0.1 (파이 직결 LAN) 같은 자체 서명 인증서용 — 사용자가 체크했을 때만
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


class UploaderClient:
    """myAgent 서버 클라이언트."""

    def __init__(self, base_url: str, token: str = "", *, verify_tls: bool = True, timeout: float = 30):
        self.base_url = normalize_base_url(base_url)
        self.token = (token or "").strip()
        self.verify_tls = bool(verify_tls)
        self.timeout = float(timeout)
        self._ssl = make_ssl_context(self.verify_tls)

    # ---- 내부 도우미 ----
    def _connection(self, timeout=None):
        parsed = urlparse(self.base_url)
        timeout = self.timeout if timeout is None else timeout
        if parsed.scheme == "https":
            return http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout, context=self._ssl)
        return http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)

    def _auth_headers(self, auth=True):
        if auth and self.token:
            return {"Authorization": f"Bearer {self.token}"}
        return {}

    @staticmethod
    def _parse_json(raw):
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            data = {}
        return data

    def _json_request(self, method, path, payload=None, *, auth=True, timeout=None):
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        headers = {"Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        headers.update(self._auth_headers(auth))
        conn = self._connection(timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        except ssl.SSLError as exc:
            raise ApiError(f"TLS 연결 오류: {exc}") from exc
        except OSError as exc:
            raise ApiError(f"서버에 연결하지 못했습니다: {exc}") from exc
        finally:
            conn.close()
        data = self._parse_json(raw)
        if status >= 400:
            message = data.get("error") if isinstance(data, dict) else None
            code = data.get("code") if isinstance(data, dict) else None
            raise ApiError(message or f"서버 오류 (HTTP {status})", status=status, code=code)
        return data

    # ---- 서버 API ----
    def ping(self):
        """GET /api/phone/ping — 토큰·저장 매체 상태 확인."""
        return self._json_request("GET", "/api/phone/ping")

    def exchange_pairing_code(self, code: str):
        """POST /api/phone/pairing/exchange — 1회용 페어링 코드를 기기 토큰으로 교환 (비인증)."""
        return self._json_request("POST", "/api/phone/pairing/exchange", {"code": str(code or "").strip()}, auth=False)

    def check_hashes(self, hashes, *, batch_size=DEFAULT_BATCH_SIZE, progress=None, cancel=None):
        """sha256 목록을 배치(최대 1,000개)로 나눠 서버에 묻고 (uploaded, deleted) 목록을 돌려줍니다.

        uploaded — 서버에 이미 있음 · deleted — 서버 정리함(photo_trash)에서 지운 사진.
        서버 응답에는 해시만 있고 경로·파일 이름 같은 정보는 없습니다.
        """
        unique = [h for h in dict.fromkeys(str(x).strip().lower() for x in (hashes or []) if x)]
        if not unique:
            return [], []
        size = max(1, min(CHECK_BATCH_MAX, int(batch_size or DEFAULT_BATCH_SIZE)))
        batches = [unique[i:i + size] for i in range(0, len(unique), size)]
        uploaded, deleted = [], []
        for idx, part in enumerate(batches):
            if cancel is not None and cancel():
                raise CancelledError()
            data = self._json_request("POST", "/api/phone/check-hashes", {"hashes": part})
            uploaded.extend(data.get("uploaded") or [])
            deleted.extend(data.get("deleted") or [])
            if progress is not None:
                progress(idx + 1, len(batches))
        return uploaded, deleted

    def upload_file(self, path, *, sha256: str, size: int = None, device_id: str = DEVICE_ID,
                    asset_id: str = None, file_name: str = None, created_at: str = None,
                    force: bool = False, progress=None, cancel=None):
        """PUT /api/phone/upload (파일 그대로 raw 본문) — 진행률 콜백(보낸 바이트, 전체 바이트).

        force=True — 사용자가 '서버에서 지운 사진'을 Yes 로 확인한 강제 업로드.
        X-Force-Upload: 1 헤더를 보내 서버가 정리함(photo_trash) 기록이 있어도 다시 저장하게 합니다."""
        path = Path(path)
        size = int(path.stat().st_size if size is None else size)
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
            "X-Device-Id": device_id,
            "X-Device-Name": DEVICE_NAME,
            "X-Asset-Id": str(asset_id or sha256),
            "X-File-Name": quote(str(file_name or path.name)),
            "X-Content-Sha256": str(sha256),
        }
        if created_at:
            headers["X-Created-At"] = created_at
        if force:
            headers[FORCE_UPLOAD_HEADER] = "1"
        headers.update(self._auth_headers())
        conn = self._connection(max(self.timeout, 120))
        sent = 0
        try:
            conn.putrequest("PUT", "/api/phone/upload")
            for key, value in headers.items():
                conn.putheader(key, value)
            conn.endheaders()
            with open(path, "rb") as fh:
                while True:
                    if cancel is not None and cancel():
                        raise CancelledError()
                    chunk = fh.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    conn.send(chunk)
                    sent += len(chunk)
                    if progress is not None:
                        progress(sent, size)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        except (CancelledError, ApiError):
            raise
        except ssl.SSLError as exc:
            raise ApiError(f"TLS 연결 오류: {exc}") from exc
        except OSError as exc:
            raise ApiError(f"업로드 중 연결 오류: {exc}") from exc
        finally:
            try:
                conn.close()
            except OSError:
                pass
        data = self._parse_json(raw)
        if status >= 400:
            message = data.get("error") if isinstance(data, dict) else None
            code = data.get("code") if isinstance(data, dict) else None
            raise ApiError(message or f"서버 오류 (HTTP {status})", status=status, code=code)
        return data
