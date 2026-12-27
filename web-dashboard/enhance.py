# -*- coding: utf-8 -*-
"""사진 ✨ 자동 보정 API — llm-dashboard `POST /v1/images/enhance` 연동 (관리자 전용).

- 원본 파일은 절대 수정하지 않습니다.
- 보정본 JPEG 는 `.runtime/enhanced_cache/` 에 사진 내용(sha256)·보기 회전·모드·강도 기준으로 캐시 저장하고,
  용량 상한(기본 1GB)을 넘으면 오래된 것부터 간단히 정리합니다(LRU 비슷한 mtime 순).
- `POST /api/photos/<id>/enhance` (관리자): body {mode?: auto|lowlight|portrait, strength?: 0~1, force?: bool}
  - 캐시가 있으면 LLM 을 다시 부르지 않고 바로 그 보정본 정보를 돌려줍니다(force=1 이면 다시 생성).
  - llm-dashboard 요청은 config.json 의 photo_ai.base_url / .env LLM_DASHBOARD_TOKEN 을 그대로 씁니다.
  - 성공·연결 끊김은 tools/llm_health.py(record_success/record_disconnect)에도 기록합니다.
- `GET /api/photos/<id>/enhanced?mode=...&strength=...` (로그인한 사용자 · 볼 수 있는 사진만):
  캐시된 보정본 JPEG 를 돌려줍니다(아직 없으면 404 JSON).
- 비관리자에게는 민감·숨김 사진 정보가 전혀 내려가지 않습니다(photos._get_visible_photo 규칙).
"""

import io
import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

from flask import Blueprint, jsonify, request, send_file

import llm_health
import photo_ai
import photo_index as pix
import photos as photos_api

bp = Blueprint("enhance", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}

ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
MODES = ("auto", "lowlight", "portrait")
MODE_LABELS = {"auto": "자동", "lowlight": "저조도", "portrait": "인물"}
DEFAULT_MODE = "auto"
DEFAULT_STRENGTH = 0.85
MAX_SOURCE_SIDE = 4096          # llm-dashboard enhance 와 같은 최대 변 길이
SOURCE_JPEG_QUALITY = 95
UPSTREAM_TIMEOUT = 180          # 초 — llm-dashboard enhance 는 보통 수 초 (photo_ai.timeout 기본 180)
CACHE_DIR = pix.PROJECT_ROOT / ".runtime" / "enhanced_cache"
MAX_CACHE_BYTES = 1024 ** 3     # 1GB — 넘으면 오래된 보정본부터 정리
LLM_HEALTH_SOURCE = "enhance"

_cache_lock = threading.Lock()


class EnhanceError(Exception):
    """자동 보정 요청 실패 — 화면에 그대로 보여 줄 한국어 메시지와 HTTP 상태."""

    def __init__(self, message, status=502, code="enhance_failed"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code

    def to_response(self):
        return jsonify({"ok": False, "error": self.message, "code": self.code}), self.status


def register_enhance_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _require_admin():
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    return None


def _unauthorized():
    return jsonify({"error": "Unauthorized"}), 403


# ---------------------------------------------------------------- 주소·캐시

def enhance_url(base_url):
    """photo_ai.base_url(보통 .../v1)에서 /v1/images/enhance 주소를 만듭니다."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/v1"):
        return base + "/images/enhance"
    return base + "/v1/images/enhance"


def _norm_rotation(rotation):
    try:
        return ((int(rotation or 0) % 360) + 360) % 360
    except (TypeError, ValueError):
        return 0


def _norm_strength(strength):
    value = float(strength)
    return round(min(1.0, max(0.0, value)), 2)


def cache_path_for(sha256, rotation, mode, strength):
    sha = str(sha256 or "")
    deg = _norm_rotation(rotation)
    pct = int(round(_norm_strength(strength) * 100))
    return CACHE_DIR / f"{sha[:24]}_{deg}_{mode}_{pct}.jpg"


def meta_path_for(cache_path):
    return cache_path.with_name(cache_path.name + ".json")


def find_cached_enhanced(sha256, rotation=0):
    """이 사진 내용(sha256)·보기 회전으로 이미 만들어 둔 보정본 캐시 경로를 돌려줍니다.
    여러 모드·강도가 캐시에 있으면 가장 최근에 만든 것(mtime), 같으면 기본 auto 를 고릅니다. 없으면 None.
    돌려주는 보정본 JPEG 는 prepare_source 가 보기 회전을 이미 반영해 저장한 파일입니다."""
    sha = str(sha256 or "")
    if len(sha) < 24:
        return None
    deg = _norm_rotation(rotation)
    prefix = f"{sha[:24]}_{deg}_"
    best = None
    try:
        entries = list(CACHE_DIR.iterdir())
    except OSError:
        return None
    for p in entries:
        if p.suffix != ".jpg" or not p.name.startswith(prefix):
            continue
        try:
            if not p.is_file():
                continue
            mtime = p.stat().st_mtime
        except OSError:
            continue
        key = (mtime, 1 if p.name.startswith(prefix + "auto_") else 0)
        if best is None or key > best[0]:
            best = (key, p)
    return best[1] if best else None


def _load_meta(cache_path):
    try:
        data = json.loads(meta_path_for(cache_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _prune_cache(keep=None):
    """캐시 총 용량이 MAX_CACHE_BYTES 를 넘으면 오래 쓴 것(mtime)부터 지웁니다 (keep 은 보존).
    각 보정본(.jpg)의 메타(.json)도 함께 지웁니다."""
    limit = int(MAX_CACHE_BYTES or 0)
    if limit <= 0:
        return 0
    keep_s = {str(keep)} if keep else set()
    if keep:
        keep_s.add(str(meta_path_for(keep)))
    try:
        entries = []
        total = 0
        jpg_names = set()
        for p in CACHE_DIR.iterdir():
            if not p.is_file() or p.name.endswith(".tmp"):
                continue
            if p.suffix != ".jpg":
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            size = st.st_size
            side = meta_path_for(p)
            if side.exists():
                try:
                    size += side.stat().st_size
                except OSError:
                    pass
            total += size
            jpg_names.add(p.name)
            entries.append((st.st_mtime, p, side, size))
        # 짝이 사라진 메타 파일도 정리합니다
        for p in CACHE_DIR.iterdir():
            if p.is_file() and p.suffix == ".json" and p.name[:-5] not in jpg_names:
                try:
                    p.unlink()
                except OSError:
                    pass
    except OSError:
        return 0
    if total <= limit:
        return 0
    removed = 0
    entries.sort(key=lambda e: e[0])
    for _mtime, path, side, size in entries:
        if total <= int(limit * 0.9):
            break
        if str(path) in keep_s:
            continue
        try:
            path.unlink()
        except OSError:
            continue
        try:
            if side.exists():
                side.unlink()
        except OSError:
            pass
        total -= size
        removed += 1
    return removed


# ---------------------------------------------------------------- 원본 준비 · llm-dashboard 호출

def prepare_source(src, rotation=0, max_side=MAX_SOURCE_SIDE, quality=SOURCE_JPEG_QUALITY):
    """원본 사진을 EXIF 방향과 대시보드 보기 회전을 반영한 JPEG 바이트로 만듭니다. 원본 파일은 바꾸지 않습니다."""
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    with Image.open(src) as opened:
        img = ImageOps.exif_transpose(opened)
        deg = _norm_rotation(rotation)
        if deg:
            img = img.rotate(-deg, expand=True)   # make_thumbnail 과 같은 방향(시계)
        if max(img.size) > int(max_side):
            img.thumbnail((int(max_side), int(max_side)))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=int(quality))
    return buf.getvalue()


def _record_success(latency_ms):
    try:
        llm_health.record_success(LLM_HEALTH_SOURCE, latency_ms=latency_ms)
    except Exception:
        pass


def _record_disconnect(error):
    try:
        llm_health.record_disconnect(LLM_HEALTH_SOURCE, str(error))
    except Exception:
        pass


def _header(headers, name):
    try:
        return headers.get(name)
    except Exception:
        return None


def _to_float(value, default=None):
    try:
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _to_int(value, default=None):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _to_delta(value, default=None):
    """'X-Enhance-Luma-Delta'('+8.0') · 'X-Enhance-Contrast-Delta'('+10.8%') 같은 부호·% 문자열을 숫자로."""
    if value is None:
        return default
    text = str(value).strip().replace("%", "").replace("+", "")
    return _to_float(text, default)


def _upstream_error(resp):
    data = None
    try:
        data = resp.json()
    except Exception:
        data = None
    if isinstance(data, dict) and data.get("error"):
        return str(data["error"])[:300]
    text = getattr(resp, "text", "") or ""
    return text[:300] or f"HTTP {getattr(resp, 'status_code', '?')}"


def call_llm_enhance(ai_cfg, image_bytes, mode, strength):
    """llm-dashboard POST /v1/images/enhance 로 보정본 JPEG 를 받아 (bytes, meta) 로 돌려줍니다.
    실패하면 EnhanceError(한국어 메시지·HTTP 상태)를 올립니다."""
    base_url = str((ai_cfg or {}).get("base_url") or "").strip()
    token = str((ai_cfg or {}).get("token") or "").strip()
    if not base_url or not token:
        raise EnhanceError("LLM Dashboard 주소·토큰이 설정되지 않아 자동 보정을 할 수 없습니다.",
                           503, "llm_not_configured")
    url = enhance_url(base_url)
    try:
        import requests
    except ImportError:
        raise EnhanceError("requests 모듈이 없어 LLM Dashboard 에 자동 보정을 요청할 수 없습니다.",
                           503, "requests_missing")
    headers = {"Authorization": f"Bearer {token}"}
    data = {"mode": mode, "strength": f"{_norm_strength(strength):.2f}"}
    files = {"file": ("photo.jpg", image_bytes, "image/jpeg")}

    def do_post():
        return requests.post(url, headers=headers, files=files, data=data, timeout=UPSTREAM_TIMEOUT)

    started = time.monotonic()
    try:
        resp = do_post()
    except requests.RequestException as exc:
        # PC(LLM)가 잠들었을 수 있으면 Wake-on-LAN 으로 깨워 한 번 더 시도합니다 (photo_ai._request 와 같은 규칙)
        woken = False
        try:
            if photo_ai._is_connection_failure(exc):
                woken = photo_ai.wake_llm_pc(ai_cfg)
        except Exception:
            woken = False
        if woken:
            try:
                resp = do_post()
            except requests.RequestException as exc2:
                _record_disconnect(f"{type(exc2).__name__}: {exc2}")
                raise EnhanceError("LLM PC에 연결하지 못했습니다. PC가 꺼져 있거나 llm-dashboard가 실행 중이 아니에요.",
                                   503, "llm_unreachable")
        else:
            _record_disconnect(f"{type(exc).__name__}: {exc}")
            raise EnhanceError("LLM PC에 연결하지 못했습니다. PC가 꺼져 있거나 llm-dashboard가 실행 중이 아니에요.",
                               503, "llm_unreachable")

    status_code = int(getattr(resp, "status_code", 0) or 0)
    if status_code in (401, 403):
        _record_disconnect(f"HTTP {status_code}")
        raise EnhanceError("LLM Dashboard 토큰이 거부됐습니다. llm-dashboard 관리자 설정을 확인해 주세요.",
                           502, "llm_auth_failed")
    if status_code >= 400:
        detail = _upstream_error(resp)
        _record_disconnect(f"HTTP {status_code}: {getattr(resp, 'text', '')[:160]}")
        if status_code == 503:
            raise EnhanceError(f"LLM 자동 보정 엔진을 쓸 수 없습니다: {detail}", 503, "enhance_unavailable")
        raise EnhanceError(f"자동 보정 요청 오류 {status_code}: {detail}", 502, "enhance_failed")

    body = getattr(resp, "content", b"") or b""
    if not isinstance(body, (bytes, bytearray)):
        body = bytes(body)
    if not body:
        _record_disconnect("빈 응답")
        raise EnhanceError("LLM Dashboard가 빈 보정 이미지를 보냈습니다.", 502, "empty_response")
    out_headers = getattr(resp, "headers", {}) or {}
    ctype = str(_header(out_headers, "Content-Type") or "").lower()
    if ctype and "image" not in ctype:
        raise EnhanceError("LLM Dashboard 응답이 이미지가 아닙니다.", 502, "bad_response")

    _record_success((time.monotonic() - started) * 1000.0)
    meta = {
        "engine": str(_header(out_headers, "X-Enhance-Engine") or ""),
        "mode": str(_header(out_headers, "X-Enhance-Mode") or mode),
        "elapsed_ms": _to_float(_header(out_headers, "X-Enhance-Elapsed-Ms")),
        "width": _to_int(_header(out_headers, "X-Enhance-Width")),
        "height": _to_int(_header(out_headers, "X-Enhance-Height")),
        "strength": _norm_strength(_to_float(_header(out_headers, "X-Enhance-Strength"), strength)),
        "luma_delta": _to_delta(_header(out_headers, "X-Enhance-Luma-Delta")),
        "contrast_delta": _to_delta(_header(out_headers, "X-Enhance-Contrast-Delta")),
    }
    return bytes(body), meta


def _truthy(value):
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _enhanced_url(photo_id, mode, strength):
    q = {"mode": mode, "strength": f"{_norm_strength(strength):.2f}"}
    try:
        if photos_api._show_sensitive():
            q["show_sensitive"] = "1"
    except Exception:
        pass
    return f"/api/photos/{int(photo_id)}/enhanced?{urlencode(q)}"


def _add_enhance_meta_headers(resp, meta):
    """보정본을 만든 엔진·모드·강도와 원본 대비 변화량을 응답 헤더로도 알려 줍니다(화면 보정 배지에 표시)."""
    meta = meta if isinstance(meta, dict) else {}
    engine = str(meta.get("engine") or "").strip()
    if engine:
        resp.headers["X-Enhance-Engine"] = engine
    mode = str(meta.get("mode") or "").strip()
    if mode:
        resp.headers["X-Enhance-Mode"] = mode
    strength = _to_float(meta.get("strength"))
    if strength is not None:
        resp.headers["X-Enhance-Strength"] = f"{_norm_strength(strength):.2f}"
    luma = _to_delta(meta.get("luma_delta"))
    if luma is not None:
        resp.headers["X-Enhance-Luma-Delta"] = f"{luma:+.1f}"
    contrast = _to_delta(meta.get("contrast_delta"))
    if contrast is not None:
        resp.headers["X-Enhance-Contrast-Delta"] = f"{contrast:+.1f}%"
    return resp


def _parse_mode_strength(body=None):
    body = body if isinstance(body, dict) else {}
    mode = str(body.get("mode") or request.args.get("mode") or DEFAULT_MODE).strip().lower()
    if mode not in MODES:
        raise ValueError(f"모르는 보정 모드입니다: {mode} ({', '.join(MODES)} 중 하나)")
    raw = body.get("strength", request.args.get("strength", DEFAULT_STRENGTH))
    try:
        strength = float(raw)
    except (TypeError, ValueError):
        raise ValueError("strength 는 0.0~1.0 사이 숫자여야 합니다")
    if not (0.0 <= strength <= 1.0):
        raise ValueError("strength 는 0.0~1.0 사이여야 합니다")
    return mode, _norm_strength(strength)


# ---------------------------------------------------------------- API

@bp.route("/api/photos/<int:photo_id>/enhance", methods=["POST"])
def api_photo_enhance(photo_id):
    """사진 자동 보정 (관리자). body: {mode?: auto|lowlight|portrait, strength?: 0.0~1.0, force?: bool}.
    원본 파일은 바꾸지 않고 .runtime/enhanced_cache/ 에 보정본 JPEG 를 캐시합니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = photos_api._json_object()
    try:
        mode, strength = _parse_mode_strength(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    force = _truthy(body.get("force")) or _truthy(request.args.get("force"))
    conn, cfg = photos_api._db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        prow = photos_api._get_visible_photo(conn, photo_id, allow_sensitive=True)
        if prow is None:
            return jsonify({"error": "not found"}), 404
        if (prow["media_type"] or "image") != "image":
            return jsonify({"error": "동영상은 자동 보정을 할 수 없습니다"}), 400
        sha = prow["sha256"]
        rotation = _norm_rotation(prow["rotation"])
        cache = cache_path_for(sha, rotation, mode, strength)
        if cache.exists() and not force:
            meta = _load_meta(cache)
            meta.update({"ok": True, "success": True, "cached": True, "photo_id": photo_id,
                         "mode": mode, "strength": strength,
                         "url": _enhanced_url(photo_id, mode, strength)})
            return _add_enhance_meta_headers(jsonify(meta), meta)
        src = photos_api._source_path(conn, cfg, photo_id)
        if src is None:
            return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 409
        try:
            image_bytes = prepare_source(src, rotation)
        except Exception as exc:
            return jsonify({"error": f"원본 이미지를 읽지 못했습니다: {type(exc).__name__}: {exc}"}), 415
        ai_cfg = photo_ai.load_ai_config()
        try:
            out_bytes, meta = call_llm_enhance(ai_cfg, image_bytes, mode, strength)
        except EnhanceError as exc:
            return exc.to_response()
        with _cache_lock:
            _atomic_write(cache, out_bytes)
            meta = dict(meta, photo_id=int(photo_id), mode=mode, strength=strength,
                        bytes=len(out_bytes), sha256=sha, rotation=rotation,
                        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            _atomic_write(meta_path_for(cache), json.dumps(meta, ensure_ascii=False).encode("utf-8"))
            _prune_cache(keep=cache)
        return _add_enhance_meta_headers(jsonify({"ok": True, "success": True, "cached": False, "photo_id": int(photo_id),
                        "mode": mode, "strength": strength,
                        "url": _enhanced_url(photo_id, mode, strength),
                        "engine": meta.get("engine") or "", "width": meta.get("width"),
                        "height": meta.get("height"), "elapsed_ms": meta.get("elapsed_ms"),
                        "luma_delta": meta.get("luma_delta"), "contrast_delta": meta.get("contrast_delta"),
                        "bytes": len(out_bytes)}), meta)
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/enhanced")
def api_photo_enhanced(photo_id):
    """캐시해 둔 자동 보정본 JPEG (로그인한 사용자 · 볼 수 있는 사진만). 아직 없으면 404 JSON."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    try:
        mode, strength = _parse_mode_strength()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    conn, _cfg = photos_api._db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        prow = photos_api._get_visible_photo(conn, photo_id)
        if prow is None:
            return jsonify({"error": "not found"}), 404
        if (prow["media_type"] or "image") != "image":
            return jsonify({"error": "동영상은 자동 보정을 할 수 없습니다"}), 400
        cache = cache_path_for(prow["sha256"], _norm_rotation(prow["rotation"]), mode, strength)
        if not cache.exists():
            return jsonify({"error": "보정본이 아직 없습니다. 먼저 ✨ 자동 보정을 눌러 주세요.",
                            "code": "not_found"}), 404
        try:
            resp = send_file(cache, mimetype="image/jpeg")
        except OSError:
            return jsonify({"error": "보정본 파일을 읽지 못했습니다"}), 404
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Enhance-Cached"] = "1"
        _add_enhance_meta_headers(resp, _load_meta(cache))
        return resp
    finally:
        conn.close()
