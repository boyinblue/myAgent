# -*- coding: utf-8 -*-
"""대시보드 👥 인물 라벨링(얼굴) API — 관리자 전용.

- 사진 속 얼굴(photo_faces)과 이름 붙인 사람(people)을 관리합니다.
- 모든 /api/faces/* 요청은 관리자(is_admin)만 쓸 수 있습니다 (비관리자·익명은 403 admin_required).
  민감(photo_flags.sensitive)·숨김(photo_flags.hidden) 사진의 얼굴도 이 화면 밖으로 나가지 않습니다.
- 얼굴 크롭은 원본 사진(photo_files → 연결된 매체)에서 Pillow 로 잘라 160×160 JPEG 로 돌려줍니다.
  얼굴 검출 때 쓴 사진 방향(EXIF 회전 + 대시보드 보기 회전)과 같은 방향으로 잘라 bbox 를 맞춥니다.
- 클러스터링·임베딩 계산은 tools/photo_faces.py 의 순수 파이썬 구현을 그대로 씁니다.
"""

import io
import os
import sqlite3
import threading

from flask import Blueprint, Response, jsonify, request, send_file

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

@bp.route("/api/faces/cluster", methods=["POST"])
def api_faces_cluster():
    """이름 없는 얼굴들을 비슷한 끼리 다시 묶습니다. body: {threshold?: 0.45}"""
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
        return jsonify({"ok": True, "success": True, "threshold": threshold, **res})
    finally:
        conn.close()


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
