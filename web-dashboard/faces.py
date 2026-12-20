# -*- coding: utf-8 -*-
"""대시보드 👥 인물 라벨링(얼굴) API — 관리자 전용.

- 사진 속 얼굴(photo_faces)과 이름 붙인 사람(people)을 관리합니다.
- 모든 /api/faces/* 요청은 관리자(is_admin)만 쓸 수 있습니다 (비관리자·익명은 403 admin_required).
  민감(photo_flags.sensitive)·숨김(photo_flags.hidden) 사진의 얼굴도 이 화면 밖으로 나가지 않습니다.
- 얼굴 크롭은 원본 사진(photo_files → 연결된 매체)에서 Pillow 로 잘라 160×160 JPEG 로 돌려줍니다.
  얼굴 검출 때 쓴 사진 방향(EXIF 회전 + 대시보드 보기 회전)과 같은 방향으로 잘라 bbox 를 맞춥니다.
- 클러스터링·임베딩 계산은 tools/photo_faces.py 의 순수 파이썬 구현을 그대로 씁니다.
- Pixel(tools/photo_ai.py)이 사람 사진 분석을 마치면 /internal/faces/auto-scan(로컬 전용)을 불러
  Face 가 스스로 출근합니다 (auto_trigger_face_scan · 쿨다운 300초 · DASHBOARD_FACE_AUTO_SCAN=0 이면 꺼짐).
"""

import io
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime

from flask import Blueprint, Response, current_app, jsonify, request, send_file

import photo_ai
import photo_faces as pf
import photos as photos_api
import photo_index as pix

try:   # 살짝 잘린 사진 파일도 열 수 있게 (기본 Pillow 는 OSError: image file is truncated)
    from PIL import ImageFile as _PILImageFile
    _PILImageFile.LOAD_TRUNCATED_IMAGES = True
except ImportError:
    pass

bp = Blueprint("faces", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}

ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
REMOTE_STATUS_TIMEOUT = 1.5     # PC 가 잠들어 있으면 빨리 포기 (대시보드가 멈추지 않게)
FACE_CROP_SIZE = 160            # 얼굴 미리보기 한 변(px)
FACE_CROP_PADDING = 0.25        # bbox 둘레에 25% 여유
FACE_CROP_QUALITY = 84
CLUSTERS_MAX_LIMIT = 200
CLUSTERS_SAMPLE_COUNT = 4
CROP_CACHE_DIR = pix.THUMB_DIR.parent / "face_crops"
SCAN_DEFAULT_LIMIT = 50         # 대시보드 🔍 얼굴 스캔 기본 사진 수 (0 = 전체)
SCAN_MAX_LIMIT = 50000

# Pixel(tools/photo_ai.py)이 사람 사진 분석을 마치면 Face 가 스스로 출근합니다.
# - DASHBOARD_FACE_AUTO_SCAN=0 으로 끌 수 있고, TESTING·단위 테스트 실행 중에는 스레드를 띄우지 않습니다.
# - 사진이 한 장씩 들어와도 GPU 를 계속 붙잡지 않도록 자동 출근 사이에 쿨다운(기본 300초)을 둡니다.
AUTO_SCAN_ENV = "DASHBOARD_FACE_AUTO_SCAN"
AUTO_SCAN_COOLDOWN_ENV = "DASHBOARD_FACE_AUTO_SCAN_COOLDOWN"
AUTO_SCAN_COOLDOWN_SECONDS = 300
AUTO_SCAN_SOURCE = "pixel"
INTERNAL_AUTO_SCAN_PATH = "/internal/faces/auto-scan"
_PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP")
_INTERNAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

# 배경 얼굴 스캔의 진행 상태 (GET /api/faces/status 의 scan 필드로 나갑니다)
_SCAN_LOCK = threading.Lock()
_scan_thread = None
_AUTO_LOCK = threading.Lock()
_auto_scan_state = {"last_attempt_at": 0.0, "last_started_at": 0.0, "last_reason": None, "last_message": ""}


def _default_scan_state():
    return {
        "running": False, "done": 0, "total": 0, "faces_found": 0, "matched": 0,
        "errors": 0, "last_error": None, "started_at": None, "finished_at": None,
        "last_message": "", "limit": SCAN_DEFAULT_LIMIT, "only_people": True,
        "redo": False, "stopped": False,
    }


_scan_state = _default_scan_state()


def _scan_snapshot_locked():
    return dict(_scan_state)


def get_scan_state():
    """지금 얼굴 스캔 상태의 복사본."""
    with _SCAN_LOCK:
        return _scan_snapshot_locked()


def get_face_scan_state():
    """사무실 직원 Face 가 읽는 가벼운 스캔 상태 스냅샷 (스레드 안전한 복사본).

    돌려주는 필드: running, done, total, faces_found, matched, errors, last_error,
    started_at, finished_at, last_message, stopped (그 밖의 limit·only_people·redo 포함).
    """
    return get_scan_state()


def _scan_update(**changes):
    with _SCAN_LOCK:
        _scan_state.update(changes)


def _reset_scan_state():
    """테스트용: 스캔 상태를 처음으로 되돌립니다 (진행 중이 아닐 때만)."""
    global _scan_thread
    with _SCAN_LOCK:
        if _scan_state.get("running"):
            return False
        _scan_state.clear()
        _scan_state.update(_default_scan_state())
        _scan_thread = None
        return True


def reset_auto_scan_state():
    """테스트용: 자동 출근 쿨다운·마지막 결과 기록을 처음으로 되돌립니다."""
    with _AUTO_LOCK:
        _auto_scan_state.update({"last_attempt_at": 0.0, "last_started_at": 0.0,
                                 "last_reason": None, "last_message": ""})


def _on_scan_progress(info):
    """tools/photo_faces.py scan_faces 가 사진마다 부르는 진행 콜백."""
    info = info if isinstance(info, dict) else {}
    done = int(info.get("done") or 0)
    total = int(info.get("total") or 0)
    faces = int(info.get("faces") or 0)
    if total > 0:
        msg = f"스캔 중 · {done}/{total}장 · 얼굴 {faces}개 발견"
    elif done > 0:
        msg = f"스캔 중 · {done}장 · 얼굴 {faces}개 발견"
    else:
        msg = "스캔 중…"
    _scan_update(done=done, total=total, faces_found=faces,
                 matched=int(info.get("matched") or 0),
                 errors=int(info.get("failed") or 0),
                 stopped=bool(info.get("stopped")), last_message=msg)


def _scan_log(msg):
    """scan_faces 의 log 출력을 받아 마지막 오류·메시지를 상태에 남깁니다."""
    text = str(msg or "")
    if text.startswith("[!]"):
        _scan_update(last_error=text[3:].strip() or text, last_message=text)
    elif text.startswith("[+]"):
        _scan_update(last_message=text)


def _execute_scan(limit, only_people, redo, progress, log):
    """배경 스레드에서 실제 얼굴 스캔을 실행합니다 (테스트에서는 이 함수를 바꿔 끼웁니다)."""
    conn, cfg = _db()
    if conn is None:
        raise RuntimeError("photo index DB가 없습니다")
    try:
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
        except sqlite3.Error:
            pass
        ai_cfg = photo_ai.load_ai_config()
        return pf.scan_faces(conn, cfg, ai_cfg, limit=limit, only_people=only_people, redo=redo,
                             log=log, progress=progress)
    finally:
        conn.close()


def _auto_cluster_after_scan(faces_found):
    """얼굴 스캔이 끝난 뒤 이름 없는 얼굴을 비슷한 끼리 자동으로 묶습니다.

    새 얼굴이 발견됐거나(faces_found > 0) cluster_id 가 비어 있는 미분류 얼굴이 있을 때만
    pf.cluster_unassigned_faces(conn) 를 부르고 그 결과를 돌려줍니다.
    """
    conn, _ = _db()
    if conn is None:
        return None
    try:
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
        except sqlite3.Error:
            pass
        if int(faces_found or 0) <= 0:
            row = conn.execute(
                "SELECT 1 FROM photo_faces WHERE person_id IS NULL AND cluster_id IS NULL LIMIT 1"
            ).fetchone()
            if row is None:
                return None
        return pf.cluster_unassigned_faces(conn)
    finally:
        conn.close()


def _scan_worker(limit, only_people, redo):
    try:
        res = _execute_scan(limit=limit, only_people=only_people, redo=redo,
                            progress=_on_scan_progress, log=_scan_log)
        res = res if isinstance(res, dict) else {}
        scanned = int(res.get("scanned") or 0)
        faces = int(res.get("faces") or 0)
        matched = int(res.get("matched") or 0)
        failed = int(res.get("failed") or 0)
        stopped = bool(res.get("stopped"))
        with _SCAN_LOCK:
            last_error = _scan_state.get("last_error")
            total = int(_scan_state.get("total") or 0)
        total = total or scanned
        if stopped:
            err = last_error or "스캔이 중간에 멈췄습니다."
            message = f"중단됨 · {err}"
            _scan_update(running=False, finished_at=pix.now_iso(), done=scanned, total=total,
                         faces_found=faces, matched=matched, errors=failed, stopped=True,
                         last_error=err, last_message=message)
        else:
            cluster_res = None
            try:
                cluster_res = _auto_cluster_after_scan(faces)
            except Exception:
                cluster_res = None   # 자동 묶기 실패는 스캔 결과를 망치지 않습니다
            clusters = int((cluster_res or {}).get("cluster_count") or 0)
            cluster_note = f" · {clusters}개 그룹으로 묶음" if clusters > 0 else ""
            if scanned == 0 and failed == 0:
                if only_people:
                    message = "새로 스캔할 사진이 없습니다. '인물 사진 우선'을 끄고 다시 시도해 보세요."
                else:
                    message = "새로 스캔할 사진이 없습니다. (이미 얼굴을 스캔한 사진이거나 민감·숨김 사진뿐이에요)"
                message += cluster_note
                _scan_update(running=False, finished_at=pix.now_iso(), done=0, total=total,
                             faces_found=0, matched=0, errors=0, stopped=False,
                             last_error=None, last_message=message)
            else:
                message = f"완료 · {scanned}장 중 얼굴 {faces}개 발견"
                if matched:
                    message += f" (자동 일치 {matched}개)"
                message += cluster_note
                _scan_update(running=False, finished_at=pix.now_iso(), done=scanned, total=total,
                             faces_found=faces, matched=matched, errors=failed, stopped=False,
                             last_error=None, last_message=message)
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        _scan_update(running=False, finished_at=pix.now_iso(), stopped=True,
                     last_error=message, last_message=f"스캔 오류 · {message}")
    finally:
        _invalidate()


def _scan_engine_error(engine):
    """얼굴 스캔을 시작할 수 없는 엔진 상태면 (code, 안내 문구), 시작할 수 있으면 None."""
    if not engine.get("reachable"):
        return ("engine_unreachable",
                "얼굴 검출 엔진(llm-dashboard PC)에 연결하지 못했습니다. PC가 켜져 있고 llm-dashboard가 실행 중인지 확인해 주세요.")
    if not engine.get("available"):
        hint = engine.get("install_hint") or ""
        return ("engine_unavailable",
                "얼굴 검출 엔진(InsightFace)이 설치되어 있지 않습니다." + (f" {hint}" if hint else ""))
    if not engine.get("loaded") and engine.get("error"):
        return "engine_error", f"얼굴 검출 엔진 로드 오류: {engine.get('error')}"
    return None


def _scan_engine_block(engine):
    """얼굴 스캔을 시작할 수 없는 엔진 상태면 503 응답을 돌려줍니다."""
    err = _scan_engine_error(engine)
    if not err:
        return None
    code, message = err
    return jsonify({"error": message, "code": code, "remote_engine": engine}), 503


def register_face_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _require_admin():
    """관리자가 아니면 403 admin_required 응답을, 관리자면 None 을 돌려줍니다."""
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    return None


def _db():
    """사진 DB 연결. photos.py 와 같은 연결(_db)을 써서 테스트·설정이 한곳에서 맞춰집니다."""
    return photos_api._db()


def _invalidate():
    try:
        photos_api._invalidate_caches()
    except Exception:
        pass


def _crop_url(face_id):
    return f"/api/faces/crop/{int(face_id)}"


def _samples(conn, where_sql, params, limit=CLUSTERS_SAMPLE_COUNT):
    rows = conn.execute(
        f"SELECT id FROM photo_faces WHERE {where_sql} ORDER BY COALESCE(score, 0) DESC, id ASC LIMIT ?",
        (*params, int(limit))).fetchall()
    return [int(r[0]) for r in rows]


def _samples_payload(ids):
    return {
        "sample_face_ids": ids,
        "sample_face_id": ids[0] if ids else None,
        "crop_urls": [_crop_url(i) for i in ids],
        "crop_url": _crop_url(ids[0]) if ids else None,
        "samples": [{"face_id": i, "url": _crop_url(i)} for i in ids],
    }


# ---------------------------------------------------------------- 상태·목록

@bp.route("/api/faces/status")
def api_faces_status():
    """얼굴/사람 숫자와 llm-dashboard 얼굴 엔진 상태(짧게 확인, PC 가 잠들면 실패해도 그만)."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        data = pf.face_stats(conn)
    finally:
        conn.close()
    try:
        ai_cfg = photo_ai.load_ai_config()
        engine = pf.remote_engine_status(ai_cfg.get("base_url") or "", timeout=REMOTE_STATUS_TIMEOUT,
                                         token=ai_cfg.get("token") or None)
    except Exception as exc:   # 설정 파일 문제 등도 상태 확인을 막지 않게
        engine = {"reachable": False, "available": False, "loaded": False,
                  "error": f"{type(exc).__name__}: {exc}"}
    data["remote_engine"] = engine
    data["scan"] = get_scan_state()
    data["auto_scan"] = auto_scan_status(current_app._get_current_object())
    return jsonify(data)


@bp.route("/api/faces/clusters")
def api_faces_clusters():
    """미분류 얼굴 그룹(cluster_id)들을 사진 수 많은 순으로. 그룹마다 미리보기 얼굴 최대 4개."""
    denied = _require_admin()
    if denied:
        return denied
    try:
        limit = int(request.args.get("limit", 40))
    except (TypeError, ValueError):
        limit = 40
    limit = min(max(limit, 1), CLUSTERS_MAX_LIMIT)
    try:
        min_size = int(request.args.get("min_size", 1))
    except (TypeError, ValueError):
        min_size = 1
    min_size = max(min_size, 1)
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        rows = conn.execute(
            """SELECT cluster_id, COUNT(*) AS face_count, COUNT(DISTINCT sha256) AS photo_count
               FROM photo_faces
               WHERE person_id IS NULL AND cluster_id IS NOT NULL
               GROUP BY cluster_id
               HAVING COUNT(DISTINCT sha256) >= ?
               ORDER BY photo_count DESC, face_count DESC, cluster_id ASC
               LIMIT ?""", (min_size, limit)).fetchall()
        clusters = []
        for row in rows:
            cid = int(row["cluster_id"])
            ids = _samples(conn, "cluster_id = ? AND person_id IS NULL", (cid,))
            clusters.append({
                "cluster_id": cid,
                "count": int(row["photo_count"]),
                "photo_count": int(row["photo_count"]),
                "face_count": int(row["face_count"]),
                **_samples_payload(ids),
            })
    finally:
        conn.close()
    return jsonify({"clusters": clusters, "count": len(clusters)})


@bp.route("/api/faces/people")
def api_faces_people():
    """이름 붙인 사람들을 사진 수 많은 순으로. 사람마다 미리보기 얼굴(최대 4개)과 태그 이름."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        rows = conn.execute(
            """SELECT pe.id, pe.name, pe.note, pe.created_at, pe.updated_at,
                      COUNT(pf.id) AS face_count, COUNT(DISTINCT pf.sha256) AS photo_count
               FROM people pe LEFT JOIN photo_faces pf ON pf.person_id = pe.id
               GROUP BY pe.id
               ORDER BY photo_count DESC, face_count DESC, pe.name ASC""").fetchall()
        people = []
        for row in rows:
            pid = int(row["id"])
            ids = _samples(conn, "person_id = ?", (pid,))
            people.append({
                "id": pid,
                "person_id": pid,
                "name": row["name"],
                "note": row["note"] or "",
                "count": int(row["photo_count"]),
                "photo_count": int(row["photo_count"]),
                "face_count": int(row["face_count"]),
                "tag": row["name"],
                **_samples_payload(ids),
            })
    finally:
        conn.close()
    return jsonify({"people": people, "count": len(people)})


# ---------------------------------------------------------------- 얼굴 크롭

def _photo_source(conn, cfg, sha256):
    """사진 내용(sha256)의 원본 파일 경로 (연결된 매체에 있을 때만)."""
    row = conn.execute("SELECT id FROM photos WHERE sha256 = ? ORDER BY id LIMIT 1", (sha256,)).fetchone()
    if row is None:
        return None
    return photos_api._source_path(conn, cfg, row[0])


def render_face_crop(src, bbox_x, bbox_y, bbox_w, bbox_h, rotation=0,
                     size=FACE_CROP_SIZE, padding=FACE_CROP_PADDING):
    """원본 사진에서 얼굴 bbox 둘레를 25% 여유 있게 잘라 size×size JPEG 바이트로 돌려줍니다.
    EXIF 방향(ImageOps.exif_transpose)과 대시보드 보기 회전을 얼굴 검출 때와 같은 방향으로 맞춥니다."""
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    with Image.open(src) as opened:
        img = ImageOps.exif_transpose(opened)
        if rotation:
            img = img.rotate(-int(rotation), expand=True)   # make_thumbnail 과 같은 방향(시계)
        img = img.convert("RGB")
        width, height = img.size
        cx = (float(bbox_x) + float(bbox_w) / 2.0) * width
        cy = (float(bbox_y) + float(bbox_h) / 2.0) * height
        side = max(float(bbox_w) * width, float(bbox_h) * height) * (1.0 + 2.0 * padding)
        side = max(side, 8.0)
        half = side / 2.0
        left, top, right, bottom = cx - half, cy - half, cx + half, cy + half
        # 사진 밖으로 넘친 부분은 사진 안으로 밀어 넣습니다 (가장자리 얼굴도 잘리지 않게)
        if left < 0:
            right -= left
            left = 0.0
        if top < 0:
            bottom -= top
            top = 0.0
        if right > width:
            left -= right - width
            right = float(width)
        if bottom > height:
            top -= bottom - height
            bottom = float(height)
        left, top = max(0.0, left), max(0.0, top)
        right, bottom = min(float(width), right), min(float(height), bottom)
        if right - left < 1 or bottom - top < 1:
            raise ValueError("얼굴 영역이 사진 밖에 있습니다")
        crop = img.crop((int(round(left)), int(round(top)), int(round(right)), int(round(bottom))))
        thumb = ImageOps.fit(crop, (int(size), int(size)), method=Image.LANCZOS, centering=(0.5, 0.5))
        buf = io.BytesIO()
        thumb.save(buf, "JPEG", quality=FACE_CROP_QUALITY)
        return buf.getvalue()


@bp.route("/api/faces/crop/<int:face_id>")
def api_face_crop(face_id):
    """얼굴 미리보기 160×160 JPEG (관리자 전용, Cache-Control: no-store)."""
    denied = _require_admin()
    if denied:
        return denied
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = conn.execute(
            "SELECT id, sha256, bbox_x, bbox_y, bbox_w, bbox_h FROM photo_faces WHERE id = ?",
            (int(face_id),)).fetchone()
        if row is None:
            return jsonify({"error": "not found"}), 404
        sha = row["sha256"]
        rot_row = conn.execute("SELECT COALESCE(rotation, 0) FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        rotation = int(rot_row[0]) if rot_row else 0
        cache = CROP_CACHE_DIR / f"{int(row['id'])}_{sha[:12]}_r{rotation}.jpg"
        if cache.exists():
            resp = send_file(cache, mimetype="image/jpeg")
            resp.headers["Cache-Control"] = "no-store"
            return resp
        src = _photo_source(conn, cfg, sha)
        if src is None:
            return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 404
        try:
            data = render_face_crop(src, row["bbox_x"], row["bbox_y"], row["bbox_w"], row["bbox_h"], rotation)
        except Exception as exc:
            return jsonify({"error": f"이미지를 열 수 없습니다: {type(exc).__name__}"}), 415
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_name(f"{cache.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, cache)
        except OSError:
            pass
        resp = Response(data, mimetype="image/jpeg")
        resp.headers["Cache-Control"] = "no-store"
        return resp
    finally:
        conn.close()


# ---------------------------------------------------------------- 묶기·이름 지정·관리

def _begin_face_scan(limit=SCAN_DEFAULT_LIMIT, only_people=True, redo=False, engine=None):
    """얼굴 스캔을 배경 스레드로 시작하고 (HTTP 상태, 응답 본문) 을 돌려줍니다.

    POST /api/faces/scan 과 사무실 직원 Face 의 '부르기'(start_face_scan_from_office),
    Pixel 분석 뒤 자동 출근(auto_trigger_face_scan)이 같은 엔진 확인·진행 상태 초기화·
    _scan_worker 를 함께 씁니다. engine 이 주어지면 그 확인 결과를 그대로 씁니다.
    """
    global _scan_thread
    limit = min(max(int(limit), 0), SCAN_MAX_LIMIT)
    only_people = only_people is not False
    redo = redo is True

    def running_payload():
        return {"error": "이미 얼굴 스캔이 진행 중입니다. 끝난 뒤 다시 시도해 주세요.",
                "code": "scan_running", "scan": _scan_snapshot_locked()}

    with _SCAN_LOCK:
        if _scan_state.get("running"):
            return 409, running_payload()

    conn, _ = _db()
    if conn is None:
        return 404, {"error": "photo index DB가 없습니다"}
    conn.close()

    if engine is None:
        try:
            ai_cfg = photo_ai.load_ai_config()
            engine = pf.remote_engine_status(ai_cfg.get("base_url") or "", timeout=REMOTE_STATUS_TIMEOUT,
                                             token=ai_cfg.get("token") or None)
        except Exception as exc:
            engine = {"reachable": False, "available": False, "loaded": False,
                      "error": f"{type(exc).__name__}: {exc}"}
    err = _scan_engine_error(engine)
    if err:
        code, message = err
        return 503, {"error": message, "code": code, "remote_engine": engine}

    with _SCAN_LOCK:
        if _scan_state.get("running"):
            return 409, running_payload()
        _scan_state.clear()
        _scan_state.update(_default_scan_state())
        _scan_state.update({
            "running": True, "started_at": pix.now_iso(), "finished_at": None,
            "limit": limit, "only_people": only_people, "redo": redo,
            "last_message": "스캔 준비 중…",
        })
        snapshot = _scan_snapshot_locked()
    worker = threading.Thread(target=_scan_worker, args=(limit, only_people, redo),
                              name="face-scan", daemon=True)
    _scan_thread = worker
    worker.start()
    return 202, {"ok": True, "started": True, "scan": snapshot}


def start_face_scan_from_office(limit=SCAN_DEFAULT_LIMIT, only_people=True):
    """사무실 직원 Face 의 '부르기' 에서 얼굴 스캔을 시작합니다 (관리자 확인은 office API 에서 먼저 함).

    POST /api/faces/scan 과 같은 _begin_face_scan · _scan_worker 를 씁니다.
    이미 진행 중·엔진 연결 불가·InsightFace 없음·DB 없음 모두 (False, 한국어 안내) 로 돌려주고
    어떤 경우에도 예외를 밖으로 던지지 않습니다.
    """
    try:
        if isinstance(limit, bool) or limit is None:
            raw = SCAN_DEFAULT_LIMIT
        elif isinstance(limit, str):
            key = limit.strip().lower()
            raw = 0 if key in ("", "all", "전체") else int(limit)
        else:
            raw = int(limit)
    except (TypeError, ValueError):
        raw = SCAN_DEFAULT_LIMIT
    limit = min(max(raw, 0), SCAN_MAX_LIMIT)
    try:
        status, payload = _begin_face_scan(limit, only_people is not False, False)
    except Exception as exc:   # 무슨 일이 있어도 사무실 호출이 500 으로 끊기지 않게
        return False, f"얼굴 스캔을 시작하지 못했습니다: {type(exc).__name__}: {exc}"
    if status == 202:
        scope = "전체" if limit == 0 else f"최대 {limit:,}장"
        return True, f"얼굴 스캔을 시작했습니다. ({scope})"
    if status == 409:
        return False, "이미 얼굴 스캔이 진행 중입니다. 끝나면 다시 불러 주세요."
    return False, payload.get("error") or "얼굴 스캔을 시작하지 못했습니다."


# ---------------------------------------------------------------- Pixel → Face 자동 출근

def _running_under_test_runner():
    """단위 테스트(unittest/pytest) 안에서는 자동 스레드를 띄우지 않습니다 (iphone_usb·pi_metrics 와 같은 규칙)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    main_mod = sys.modules.get("__main__")
    spec = getattr(main_mod, "__spec__", None)
    if str(getattr(spec, "name", "") or "").split(".")[0] in ("unittest", "pytest"):
        return True
    main_file = os.path.basename(getattr(main_mod, "__file__", "") or "")
    if main_file.startswith("test_") or main_file.endswith("_test.py") or main_file in ("pytest", "py.test"):
        return True
    return False


def auto_scan_enabled(app=None):
    """자동 얼굴 스캔 사용 여부. DASHBOARD_FACE_AUTO_SCAN=0 · TESTING · 단위 테스트 실행 중이면 꺼짐."""
    raw = str(os.environ.get(AUTO_SCAN_ENV, "1") or "1").strip().lower()
    if raw in ("0", "false", "off", "no"):
        return False
    if app is not None and bool(getattr(app, "config", {}).get("TESTING")):
        return False
    if _running_under_test_runner():
        return False
    return True


def auto_scan_cooldown():
    raw = str(os.environ.get(AUTO_SCAN_COOLDOWN_ENV, "") or "").strip()
    try:
        value = float(raw) if raw else float(AUTO_SCAN_COOLDOWN_SECONDS)
    except ValueError:
        value = float(AUTO_SCAN_COOLDOWN_SECONDS)
    return max(0.0, value)


def _epoch_to_iso(ts):
    try:
        value = float(ts or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        return None
    return datetime.fromtimestamp(value).astimezone().isoformat(timespec="seconds")


def get_auto_scan_state():
    """자동 출근 기록의 복사본."""
    with _AUTO_LOCK:
        return dict(_auto_scan_state)


def auto_scan_status(app=None):
    """GET /api/faces/status 의 auto_scan 필드: 켜져 있는지·쿨다운·마지막 시도 결과."""
    with _AUTO_LOCK:
        state = dict(_auto_scan_state)
    cooldown = auto_scan_cooldown()
    last_attempt = float(state.get("last_attempt_at") or 0.0)
    remaining = 0
    if last_attempt and cooldown > 0:
        remaining = max(0, int(cooldown - (time.time() - last_attempt)))
    return {
        "enabled": auto_scan_enabled(app),
        "cooldown_seconds": cooldown,
        "cooldown_remaining": remaining,
        "last_attempt_at": _epoch_to_iso(last_attempt),
        "last_started_at": _epoch_to_iso(state.get("last_started_at")),
        "last_reason": state.get("last_reason"),
        "last_message": state.get("last_message") or "",
    }


def _record_auto_attempt(reason, message, started=False):
    now = time.time()
    with _AUTO_LOCK:
        _auto_scan_state["last_attempt_at"] = now
        _auto_scan_state["last_reason"] = reason
        _auto_scan_state["last_message"] = str(message or "")
        if started:
            _auto_scan_state["last_started_at"] = now


def _clean_photo_ids(photo_ids):
    out = []
    for value in photo_ids or []:
        if isinstance(value, bool):
            continue
        try:
            num = int(value)
        except (TypeError, ValueError):
            continue
        if num > 0:
            out.append(num)
    return out


def auto_trigger_face_scan(source=AUTO_SCAN_SOURCE, photo_ids=None, reason="", app=None,
                           limit=None, only_people=True):
    """Pixel 이 사람 사진 분석을 마치면 Face 를 자동으로 출근시킵니다 (스레드는 여기 한곳에서만 시작).

    건너뛰는 경우(모두 예외 없이 결과 dict 로 돌려줍니다):
      - DASHBOARD_FACE_AUTO_SCAN=0 · TESTING · 단위 테스트 실행 중 → reason="disabled"
      - 이미 얼굴 스캔이 진행 중 → reason="already_running"
      - 쿨다운(기본 300초) 안 → reason="cooldown" (엔진에 묻지도 않고 바로 돌려줌)
      - photo index DB 없음 → reason="no_db"
      - llm-dashboard 연결 불가 / InsightFace 없음 / 모델 로드 오류 → reason=engine_unreachable·engine_unavailable·engine_error
    돌려줌: {"started": bool, "reason": str, "message": str, ...}
    """
    source = str(source or AUTO_SCAN_SOURCE)
    out = {"started": False, "reason": "", "message": "", "source": source}
    try:
        if not auto_scan_enabled(app):
            out.update(reason="disabled", message="자동 얼굴 스캔이 꺼져 있습니다.")
            return out
        with _SCAN_LOCK:
            if _scan_state.get("running"):
                out.update(reason="already_running", message="이미 얼굴 스캔이 진행 중입니다.")
                return out
        cooldown = auto_scan_cooldown()
        with _AUTO_LOCK:
            last_attempt = float(_auto_scan_state.get("last_attempt_at") or 0.0)
        if cooldown > 0 and last_attempt and time.time() - last_attempt < cooldown:
            remaining = max(1, int(cooldown - (time.time() - last_attempt)) + 1)
            out.update(reason="cooldown", message=f"방금 얼굴 스캔을 확인해 잠시 쉬는 중입니다 ({remaining}초 뒤 다시).",
                       retry_after=remaining)
            return out

        conn, _ = _db()
        if conn is None:
            out.update(reason="no_db", message="photo index DB가 없습니다")
            return out
        conn.close()

        try:
            ai_cfg = photo_ai.load_ai_config()
            engine = pf.remote_engine_status(ai_cfg.get("base_url") or "", timeout=REMOTE_STATUS_TIMEOUT,
                                             token=ai_cfg.get("token") or None)
        except Exception as exc:
            engine = {"reachable": False, "available": False, "loaded": False,
                      "error": f"{type(exc).__name__}: {exc}"}
        err = _scan_engine_error(engine)
        if err:
            code, message = err
            _record_auto_attempt(code, message)
            out.update(reason=code, message=message, remote_engine=engine)
            return out

        scan_limit = SCAN_DEFAULT_LIMIT if limit is None else limit
        status, payload = _begin_face_scan(scan_limit, only_people is not False, False, engine=engine)
        if status == 202:
            message = "인물 사진이 도착해 얼굴 스캔을 자동으로 시작했습니다."
            _record_auto_attempt("started", message, started=True)
            # 3D 사무실에 Pixel → Face 전달 애니메이션을 남깁니다 (office 는 faces 를 import 하므로 함수 안에서 가져옴)
            ids = _clean_photo_ids(photo_ids)
            try:
                import office
                office.record_handoff(["face"], photo_id=(max(ids) if ids else None), kind="photo", sender=source)
            except Exception:
                pass
            out.update(started=True, reason="started", message=message, scan=payload.get("scan"))
            return out
        if status == 409:
            out.update(reason="already_running", message="이미 얼굴 스캔이 진행 중입니다.")
            return out
        code = payload.get("code") or "engine_error"
        message = payload.get("error") or "얼굴 스캔을 시작하지 못했습니다."
        _record_auto_attempt(code, message)
        out.update(reason=code, message=message, remote_engine=payload.get("remote_engine") or engine)
        return out
    except Exception as exc:   # 자동 출근 실패가 사진 분석·화면을 막지 않게
        out.update(reason="error", message=f"{type(exc).__name__}: {exc}")
        return out


def _is_internal_request():
    """라즈베리파이 자신(루프백)에서 프록시를 거치지 않고 직접 온 요청인지.
    Apache·ngrok 은 프록시 헤더를 붙이고, 집 LAN·외부에서 직접 부른 요청은 루프백이 아니라서 거부됩니다."""
    if (request.remote_addr or "").strip() not in {"127.0.0.1", "::1"}:
        return False
    if any(name in request.headers for name in _PROXY_HEADERS):
        return False
    host = (request.headers.get("Host") or "").strip().lower()
    if host.startswith("["):
        hostname = host[1:].split("]", 1)[0]
    else:
        hostname = host.split(":", 1)[0]
    return hostname in _INTERNAL_HOSTS


@bp.route(INTERNAL_AUTO_SCAN_PATH, methods=["POST"])
def api_internal_face_auto_scan():
    """Pixel(tools/photo_ai.py)이 사람 사진 분석을 마치면 부르는 내부 전용 자동 출근 요청.

    관리자 세션이 아니라 '이 라즈베리파이 자신에서 직접' 온 요청만 받습니다 (/api 밖 내부 경로).
    body: {source?: "pixel", processed?: int, person_count?: int, photo_ids?: [int]}
    """
    if not _is_internal_request():
        return jsonify({"error": "forbidden", "code": "internal_only"}), 403
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    result = auto_trigger_face_scan(source=str(body.get("source") or AUTO_SCAN_SOURCE),
                                    photo_ids=_clean_photo_ids(body.get("photo_ids")),
                                    app=current_app._get_current_object())
    return jsonify({"ok": bool(result.get("started")), **result}), (202 if result.get("started") else 200)


@bp.route("/api/faces/scan", methods=["POST"])
def api_faces_scan():
    """얼굴 스캔을 배경에서 시작합니다. body: {limit?: 50, only_people?: true, redo?: false}
    진행 상태는 GET /api/faces/status 의 scan 에서 확인합니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    raw_limit = body.get("limit", SCAN_DEFAULT_LIMIT)
    if raw_limit is None:
        raw_limit = SCAN_DEFAULT_LIMIT
    if isinstance(raw_limit, str):
        key = raw_limit.strip().lower()
        raw_limit = 0 if key in ("", "all", "전체") else raw_limit
    if isinstance(raw_limit, bool):
        return jsonify({"error": "limit 은 숫자여야 합니다 (0 = 전체)"}), 400
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return jsonify({"error": "limit 은 숫자여야 합니다 (0 = 전체)"}), 400
    if limit < 0:
        return jsonify({"error": "limit 은 0 이상이어야 합니다"}), 400
    only_people = body.get("only_people", True) is not False
    redo = body.get("redo", False) is True
    status, payload = _begin_face_scan(limit, only_people, redo)
    return jsonify(payload), status


@bp.route("/api/faces/cluster", methods=["POST"])
def api_faces_cluster():
    """이름 없는 얼굴들을 비슷한 끼리 다시 묶습니다. body: {threshold?: 0.45}
    결과에 assigned(묶인 얼굴 수), clusters(그룹 수), unassigned(이름 없는 얼굴 수),
    total_faces(전체 얼굴 수), message(화면 안내 문구)를 함께 돌려줍니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    try:
        threshold = float(body.get("threshold", pf.CLUSTER_THRESHOLD))
    except (TypeError, ValueError):
        threshold = pf.CLUSTER_THRESHOLD
    threshold = min(max(threshold, 0.05), 0.95)
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = pf.cluster_unassigned_faces(conn, threshold)
        total_faces = int(conn.execute("SELECT COUNT(*) FROM photo_faces").fetchone()[0])
        unassigned = int(conn.execute(
            "SELECT COUNT(*) FROM photo_faces WHERE person_id IS NULL").fetchone()[0])
    finally:
        conn.close()
    assigned = int(res.get("clustered") or 0)
    clusters = int(res.get("cluster_count") or 0)
    if total_faces == 0:
        message = "아직 스캔된 얼굴이 없어요. 먼저 '🔍 얼굴 스캔'을 눌러 주세요."
    elif assigned == 0:
        if unassigned == 0:
            message = f"모든 얼굴({total_faces:,}개)에 이미 이름이 붙어 있어요."
        else:
            message = f"묶을 수 있는 얼굴이 없어요 (미분류 {unassigned:,}개 · 임베딩 없음)."
    else:
        message = f"묶기 완료 · {clusters:,}개 그룹 생성 (미분류 {unassigned:,}개)"
    return jsonify({"ok": True, "success": True, "threshold": threshold, **res,
                    "assigned": assigned, "clusters": clusters, "unassigned": unassigned,
                    "total_faces": total_faces, "message": message})


@bp.route("/api/faces/assign", methods=["POST"])
def api_faces_assign():
    """얼굴 그룹이나 고른 얼굴에 이름을 붙입니다. body: {cluster_id, name} 또는 {face_ids: [...], name}"""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    name = body.get("name")
    tag_photos = body.get("tag_photos", True) is not False
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        if body.get("cluster_id") is not None:
            res = pf.assign_cluster_to_person(conn, body.get("cluster_id"), name, tag_photos=tag_photos)
        elif body.get("face_ids") is not None:
            face_ids = body.get("face_ids")
            if not isinstance(face_ids, list):
                return jsonify({"error": "face_ids 는 얼굴 id 목록이어야 합니다"}), 400
            res = pf.assign_faces_to_person(conn, face_ids, name, tag_photos=tag_photos)
        else:
            return jsonify({"error": "cluster_id 또는 face_ids 가 필요합니다"}), 400
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except sqlite3.IntegrityError as exc:
        return jsonify({"error": f"이미 같은 이름이 있습니다: {exc}"}), 409
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})


@bp.route("/api/faces/people/<int:person_id>", methods=["PATCH"])
def api_faces_person_update(person_id):
    """사람 이름 바꾸기({name}) 또는 다른 사람으로 합치기({merge_into_id})."""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        if body.get("merge_into_id") is not None:
            res = pf.merge_people(conn, person_id, body.get("merge_into_id"))
        elif "name" in body:
            res = pf.rename_person(conn, person_id, body.get("name"))
        else:
            return jsonify({"error": "name 또는 merge_into_id 가 필요합니다"}), 400
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except sqlite3.IntegrityError as exc:
        return jsonify({"error": f"이미 같은 이름이 있습니다: {exc}"}), 409
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})


@bp.route("/api/faces/people/<int:person_id>", methods=["DELETE"])
def api_faces_person_delete(person_id):
    """사람을 지웁니다. 얼굴 임베딩은 남겨(person_id=NULL) 다시 묶을 수 있게 합니다."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = pf.delete_person(conn, person_id)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})
