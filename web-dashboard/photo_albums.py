"""📚 앨범(연도별·월별·주제별)과 아이폰 앱의 앨범·삭제 동기화 API.

앨범은 서버에서만 만듭니다. 아이폰 앱은 보기만 합니다.
- 연도별·월별: 촬영일(photos.taken_at)로 저절로 생깁니다. 촬영일이 없는 사진은 들어가지 않습니다.
- 주제별: 관리자가 대시보드에서 이름과 태그로 만듭니다 (photo_albums). 태그 중 하나라도 붙은 사진이 담기므로,
  나중에 태그를 붙인 사진도 저절로 들어옵니다. 앨범을 지워도 사진·태그는 그대로입니다.

대시보드 (로그인):  GET /api/photos/albums · POST /api/photos/albums · DELETE /api/photos/albums/<id> (변경은 관리자)
아이폰 앱 (Bearer 기기 토큰, 비관리자 기준이라 민감·숨김 사진은 나오지 않음):
  GET /api/phone/albums · GET /api/phone/albums/photos · GET /api/phone/photos/<id>/image · …/video
  GET /api/phone/deleted — 이 기기가 올린 사진 중 서버에서 정리(삭제)한 것
"""

import json
import sqlite3
import threading

from flask import Blueprint, g, jsonify, request

import phone_upload
import photo_index as pix
import photo_system_tags as pst
import photos

bp = Blueprint("photo_albums", __name__)

TITLE_MAX = 40
PHONE_PAGE_MAX = 300
ALBUMS_TTL = 60
IOS_VIDEO = (".mp4", ".m4v", ".mov")   # 아이폰이 그대로 재생하는 형식. 나머지는 H.264 변환본을 보냅니다
KEEPER_HOPS = 10                       # 대신 남긴 사진도 정리된 경우 따라가는 최대 단계

SCHEMA = """
CREATE TABLE IF NOT EXISTS photo_albums (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    tags_json TEXT NOT NULL,            -- ["대만여행", "가오슝"] 하나라도 붙은 사진이 담깁니다
    created_at TEXT NOT NULL
)"""

_cache, _cache_lock, _inflight = {}, threading.Lock(), {}


def register_album_routes(app):
    app.register_blueprint(bp)


bp.register_error_handler(sqlite3.OperationalError, photos._db_busy_response)


# ---------------------------------------------------------------- 공용

def _has_table(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'photo_albums'").fetchone() is not None


def _topic_rows(conn):
    return conn.execute("SELECT id, title, tags_json FROM photo_albums ORDER BY title, id").fetchall() if _has_table(conn) else []


def _stored_tags(tags):
    """DB 에 있을 수 있는 표기: 입력 그대로(인물 이름은 대소문자 유지) · 소문자 · 정형 태그 별칭."""
    out = []
    for tag in tags:
        for v in (tag, tag.lower(), *pst.tag_variants(tag)):
            if v and v not in out:
                out.append(v)
    return out


def topic_where(conn, album_id):
    """주제 앨범에 담긴 사진 조건 (SQL, 값). 없는 앨범이면 아무 사진도 맞지 않는 조건."""
    try:
        wanted = int(album_id)
    except (TypeError, ValueError):
        return "0", []
    row = next((r for r in _topic_rows(conn) if r["id"] == wanted), None)
    tags = _stored_tags(json.loads(row["tags_json"])) if row else []
    if not tags:
        return "0", []
    return f"p.sha256 IN (SELECT sha256 FROM photo_tags WHERE tag IN ({','.join('?' * len(tags))}))", tags


def _summary(conn, where="1", params=()):
    """조건에 맞는 사진 수와 표지 (좋아요 → 최근 촬영). 볼 수 있고 파일이 살아 있는 사진만 셉니다."""
    return conn.execute(
        f"""SELECT COUNT(*) OVER () AS count, p.id AS cover FROM photos p
            LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
            WHERE {where} AND {photos._vis_join_clause('fl')} AND {photos.LIVE_FILE_SQL}
            ORDER BY COALESCE(fl.liked, 0) DESC, p.taken_at IS NULL, p.taken_at DESC, p.id DESC LIMIT 1""",
        list(params)).fetchone()


def _date_albums(conn):
    """촬영일로 묶은 (연도별, 월별) 앨범. 최신 순, 표지는 좋아요 → 최근 촬영."""
    rows = conn.execute(
        f"""SELECT substr(p.taken_at, 1, 7) AS month, p.id, COALESCE(fl.liked, 0) AS liked
            FROM photos p LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
            WHERE p.taken_at IS NOT NULL AND {photos._vis_join_clause('fl')} AND {photos.LIVE_FILE_SQL}
            ORDER BY p.taken_at DESC, p.id DESC""").fetchall()
    years, months = {}, {}
    for r in rows:
        for albums, key in ((years, r["month"][:4]), (months, r["month"])):
            a = albums.setdefault(key, {"key": key, "title": key.replace("-", "."), "count": 0, "cover": r["id"], "liked": 0})
            a["count"] += 1
            if r["liked"] and not a["liked"]:
                a.update(cover=r["id"], liked=1)
    return tuple([{k: v for k, v in a.items() if k != "liked"} for a in albums.values()] for albums in (years, months))


def _albums(conn, cfg):
    topics = _topic_rows(conn)

    def compute():
        years, months = _date_albums(conn)
        out = {"years": years, "months": months, "topics": []}
        for row in topics:
            where, params = topic_where(conn, row["id"])
            got = _summary(conn, where, params)
            out["topics"].append({"key": str(row["id"]), "title": row["title"], "tags": json.loads(row["tags_json"]),
                                  "count": got["count"] if got else 0, "cover": got["cover"] if got else None})
        return out

    key = (str(cfg.get("db_path")), photos._visibility_clause(), photos._data_stamp(conn, cfg.get("db_path")),
           tuple(tuple(r) for r in topics))
    return photos._cached_or_compute(_cache, _cache_lock, _inflight, key, ALBUMS_TTL, 8, compute)


# ---------------------------------------------------------------- 대시보드

@bp.route("/api/photos/albums")
def api_albums():
    if not photos._auth["is_authenticated"]():
        return photos._unauthorized()
    conn, cfg = photos._db()
    if conn is None:
        return jsonify({"years": [], "months": [], "topics": []})
    try:
        return jsonify(_albums(conn, cfg))
    finally:
        conn.close()


@bp.route("/api/photos/albums", methods=["POST"])
def api_album_create():
    """주제 앨범 만들기 (관리자). body: {title, tags: [...]} — tags 를 비우면 이름과 같은 태그를 씁니다."""
    denied = photos._require_admin()
    if denied:
        return denied
    body = photos._json_object()
    title = " ".join(str(body.get("title") or "").split())[:TITLE_MAX]
    if not title:
        return jsonify({"error": "앨범 이름을 입력하세요"}), 400
    raw = body.get("tags") if isinstance(body.get("tags"), list) else []
    tags = [t for t in dict.fromkeys(str(x).strip().lstrip("#").strip()[:photos.TAG_MAX] for x in raw) if t] or [title]
    conn, _ = photos._db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        def write():
            conn.execute(SCHEMA)
            cur = conn.execute("INSERT INTO photo_albums (title, tags_json, created_at) VALUES (?, ?, ?)",
                               (title, json.dumps(tags[:photos.TAGS_MAX], ensure_ascii=False), pix.now_iso()))
            conn.commit()
            return cur.lastrowid
        album_id = photos.with_db_retry(conn, write)
        where, params = topic_where(conn, album_id)
        got = _summary(conn, where, params)
        return jsonify({"success": True, "id": album_id, "title": title, "tags": tags, "count": got["count"] if got else 0})
    finally:
        conn.close()


@bp.route("/api/photos/albums/<int:album_id>", methods=["DELETE"])
def api_album_delete(album_id):
    """주제 앨범 지우기 (관리자). 사진과 태그는 그대로 둡니다."""
    denied = photos._require_admin()
    if denied:
        return denied
    conn, _ = photos._db()
    if conn is None or not _has_table(conn):
        if conn is not None:
            conn.close()
        return jsonify({"error": "not found"}), 404
    try:
        def write():
            cur = conn.execute("DELETE FROM photo_albums WHERE id = ?", (album_id,))
            conn.commit()
            return cur.rowcount
        if not photos.with_db_retry(conn, write):
            return jsonify({"error": "not found"}), 404
        return jsonify({"success": True})
    finally:
        conn.close()


# ---------------------------------------------------------------- 아이폰 앱: 앨범 보기

def _device_denied():
    """기기 토큰을 확인합니다. 맞으면 위젯과 같은 비관리자 열람 권한으로 사진 함수를 쓸 수 있게 하고 None."""
    if not phone_upload._authorized():
        return phone_upload._deny()
    g.device_widget = True
    return None


@bp.route("/api/phone/albums")
def api_phone_albums():
    return _device_denied() or api_albums()


@bp.route("/api/phone/albums/photos")
def api_phone_album_photos():
    """앨범 사진 (최신 촬영순). ?kind=year|month|topic&key=2026|2026-12|<앨범 id>&page=1&per_page=200"""
    denied = _device_denied()
    if denied:
        return denied
    kind, key = request.args.get("kind", ""), request.args.get("key", "")
    page = max(1, request.args.get("page", 1, type=int))
    per_page = min(PHONE_PAGE_MAX, max(1, request.args.get("per_page", 200, type=int)))
    conn, _ = photos._db()
    if conn is None:
        return jsonify({"items": [], "total": 0, "page": page})
    try:
        if kind == "topic":
            where, params = topic_where(conn, key)
        elif kind in ("year", "month") and len(key) == (4 if kind == "year" else 7):
            where, params = "p.taken_at >= ? AND p.taken_at < ? AND substr(p.taken_at, 1, ?) = ?", [key, key + "~", len(key), key]
        else:
            return jsonify({"error": "kind 는 year · month · topic 이어야 합니다"}), 400
        where += f" AND {photos._visibility_clause()} AND {photos.LIVE_FILE_SQL}"
        total = conn.execute(f"SELECT COUNT(*) FROM photos p WHERE {where}", params).fetchone()[0]
        rows = conn.execute(
            f"""SELECT p.id, p.media_type FROM photos p WHERE {where}
                ORDER BY p.taken_at IS NULL, p.taken_at DESC, p.id DESC LIMIT ? OFFSET ?""",
            [*params, per_page, (page - 1) * per_page]).fetchall()
        return jsonify({"total": total, "page": page,
                        "items": [{"id": r["id"], "video": r["media_type"] == "video"} for r in rows]})
    finally:
        conn.close()


@bp.route("/api/phone/photos/<int:photo_id>/image")
def api_phone_photo_image(photo_id):
    return _device_denied() or photos.api_photo_image(photo_id)


@bp.route("/api/phone/photos/<int:photo_id>/video")
def api_phone_photo_video(photo_id):
    """아이폰에서 바로 재생되는 동영상. 변환이 필요하면 변환을 시작하고 202 (잠시 뒤 다시 요청)."""
    denied = _device_denied()
    if denied:
        return denied
    row, src, _ = photos._compat_row(photo_id)
    if row is None:
        return jsonify({"error": "not found"}), 404
    if src is not None and src.suffix.lower() in IOS_VIDEO:
        return photos.api_photo_video(photo_id)
    if pix.compat_path(row["sha256"]).exists():
        return photos.api_photo_video_compat(photo_id)
    if src is None:
        return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 404
    return photos._compat_status(row["sha256"], src, row["duration"]), 202


# ---------------------------------------------------------------- 아이폰 앱: 서버에서 정리한 사진

@bp.route("/api/phone/deleted")
def api_phone_deleted():
    """이 기기가 올린 사진 중 서버에서 정리(삭제)한 것. ?device_id=…  서버는 알려 주기만 하고 지우지 않습니다.

    items: [{asset_id, kept, kept_asset_ids}]
      kept=false — 서버에 남은 사진이 없습니다 (직접 지운 사진).
      kept=true  — 비슷한 사진·HEIC 짝 등 대신 남긴 사진이 서버에 있습니다. kept_asset_ids 는 남긴 사진의 이 기기 asset 입니다.
    넣지 않는 것: 살아 있는 파일이 하나라도 있는 사진, 휴지통에서 되돌린 사진, 같은 내용의 사본만 정리한 사진
    (남긴 사본이 디스크에서 안 보이는 것은 지운 것이 아닐 수 있음), 휴지통 기록 없이 사라진 사진."""
    if not phone_upload._authorized():
        return phone_upload._deny()
    device_id = (request.args.get("device_id") or "").strip()
    if not device_id:
        return jsonify({"error": "device_id 가 필요합니다"}), 400
    conn = phone_upload._db()
    try:
        rows = conn.execute(
            """SELECT u.asset_id, u.sha256, t.kept_photo_id, t.photo_id
               FROM phone_uploads u JOIN photo_trash t ON t.sha256 = u.sha256 AND t.restored_at IS NULL
               LEFT JOIN photos p ON p.sha256 = u.sha256
               WHERE u.device_id = ?
                 AND NOT EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)""",
            (device_id,)).fetchall()
        assets_by_sha, keepers = {}, {}
        for r in rows:
            assets_by_sha.setdefault(r["sha256"], set()).add(r["asset_id"])
            keepers.setdefault(r["sha256"], set()).add((r["kept_photo_id"], r["kept_photo_id"] == r["photo_id"]))
        items = []
        for sha, found in keepers.items():
            others = [pid for pid, same in found if pid is None or not same]
            if not others:
                continue   # 같은 내용의 사본만 정리한 사진
            kept, kept_assets = False, set()
            for pid in others:
                state, keeper_sha = _keeper_state(conn, pid, sha)
                if state == "gone":
                    continue
                kept = True
                if keeper_sha:
                    kept_assets |= {r[0] for r in conn.execute(
                        "SELECT asset_id FROM phone_uploads WHERE device_id = ? AND sha256 = ?", (device_id, keeper_sha))}
            items += [{"asset_id": a, "kept": kept, "kept_asset_ids": sorted(kept_assets)} for a in sorted(assets_by_sha[sha])]
        return jsonify({"items": items, "total": len(items)})
    finally:
        conn.close()


def _keeper_state(conn, photo_id, origin_sha):
    """대신 남긴 사진을 따라갑니다. ("live", sha) 서버에 있음 · ("gone", None) 그것도 지움 · ("unknown", None) 알 수 없음."""
    seen = set()
    for _ in range(KEEPER_HOPS):
        if photo_id is None:
            return "gone", None
        if photo_id in seen:
            return "unknown", None
        seen.add(photo_id)
        row = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (photo_id,)).fetchone()
        if row and row["sha256"] != origin_sha and phone_upload._sha_is_live(conn, row["sha256"]):
            return "live", row["sha256"]
        nexts = [r[0] for r in conn.execute(
            """SELECT DISTINCT kept_photo_id FROM photo_trash WHERE photo_id = ? AND restored_at IS NULL
               AND (kept_photo_id IS NULL OR kept_photo_id != photo_id)""", (photo_id,))]
        if not nexts:
            return "unknown", None   # 지운 기록이 없는데 파일이 안 보임 — 지운 것으로 단정하지 않습니다
        photo_id = next((n for n in nexts if n is not None), None)
    return "unknown", None
