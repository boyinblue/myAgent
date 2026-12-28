"""📚 앨범(연도별·월별·주제별)과 아이폰 앱의 앨범·삭제 동기화 API.

앨범은 서버에서만 만듭니다. 아이폰 앱은 보기만 합니다.
- 연도별·월별: 촬영일(photos.taken_at)로 저절로 생깁니다. 촬영일이 없는 사진은 들어가지 않습니다.
- 주제별: 관리자가 대시보드에서 이름과 태그로 만듭니다 (photo_albums). 태그 중 하나라도 붙은 사진이 담기므로,
  나중에 태그를 붙인 사진도 저절로 들어옵니다. 앨범을 지워도 사진·태그는 그대로입니다.

대시보드 (로그인):  GET /api/photos/albums · POST /api/photos/albums · DELETE /api/photos/albums/<id> (변경은 관리자)
  대시보드는 연도·월 앨범을 모두 보여 줍니다.
아이폰 앱 (Bearer 기기 토큰, 비관리자 기준이라 민감·숨김 사진은 나오지 않음):
  GET /api/phone/albums · GET /api/phone/albums/photos · GET /api/phone/photos/<id>/image · …/video · …/raw
  GET /api/phone/photos/<id> — 사진 한 장의 속성 (앱의 '속성 보기': 파일명·촬영일시·해상도·용량·경로·형식/GIF·태그·메모·좋아요)
  POST /api/phone/photos/<id>/delete — 서버 휴지통(.photo_trash)으로 옮기기 (영구 삭제 아님 — 웹 삭제와 같은 pix.trash_files)
  GET /api/phone/photos/search?q=… · GET /api/phone/photos/<id>/blurred — 키워드 검색 (앱 로그인 필요).
    관리자로 로그인했으면 민감 사진도 sensitive=true 로 나오지만, 그림은 …/blurred 의 흐린 것만 받을 수 있습니다.
  앱이 로그인 세션(X-App-Session)을 보내면 그 계정의 허용 사진 태그가 모든 경로에 적용됩니다.
  아이폰 앱의 연도·월 앨범은 2016년 이후(PHONE_MIN_ALBUM_YEAR)만 보여 주고 조회할 수 있습니다. 주제 앨범은 그대로입니다.
  GET /api/phone/deleted — 이 기기가 올린 사진 중 서버에서 정리(삭제)한 것 (대신 남긴 대표 사진 정보 포함)
"""

import json
import sqlite3
import threading

from flask import Blueprint, Response, g, jsonify, request

import phone_upload
import photo_burst
import photo_index as pix
import photo_system_tags as pst
import photos
import users

bp = Blueprint("photo_albums", __name__)

TITLE_MAX = 40
PHONE_PAGE_MAX = 300
SEARCH_WORDS_MAX = 8
PHONE_MIN_ALBUM_YEAR = 2016           # 아이폰 앱 연도·월 앨범은 이 해 이후만 (웹 대시보드는 제한 없음)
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
    """촬영일로 묶은 (연도별, 월별) 앨범. 최신 순, 표지는 좋아요 → 최근 촬영.

    예전에는 사진 77,000여 행을 파이썬으로 모두 받아 루프를 돌았는데(0.5초 안팎),
    이제는 SQL 이 달마다 한 줄(운영 DB 280줄 안팎)로 집계해 돌려줍니다.
    - 달별 건수·최신 촬영일: GROUP BY 한 번 (photo_flags 는 커버링 인덱스로 조인)
    - 달별 표지(최근 촬영): idx_photos_taken 범위를 거꾸로 훑어 처음 보이는 사진 1장
    - 좋아요 표지: 좋아요가 붙은 소수만 photo_flags → photos 로 훑어 달별로 가장 최근 1장
    결과의 순서·건수·표지는 예전 루프와 같습니다.
    """
    vis, live = photos._vis_join_clause("fl"), photos.LIVE_FILE_SQL
    cover_vis = photos._vis_join_clause("fl2")   # 안쪽 조회도 같은 가시성 규칙 (p 별칭이 안쪽 photos 를 가리키도록 그대로 p 를 씁니다)
    # 숨김·민감 사진을 모두 함께 보는 관리자(조건 없음)면 photo_flags 조인을 건너뛰어 taken_at 인덱스만으로 셉니다
    flags_join = "" if vis == "1=1" else "LEFT JOIN photo_flags fl INDEXED BY idx_photo_flags_cov ON fl.sha256 = p.sha256"
    cover_join = "" if cover_vis == "1=1" else "LEFT JOIN photo_flags fl2 ON fl2.sha256 = p.sha256"
    months = {}
    for r in conn.execute(
            f"""SELECT m.month, m.count, m.latest,
                       (SELECT p.id FROM photos p {cover_join}
                         WHERE p.taken_at >= m.month AND p.taken_at < m.month || '~'
                           AND substr(p.taken_at, 1, 7) = m.month AND {cover_vis} AND {live}
                         ORDER BY p.taken_at DESC, p.id DESC LIMIT 1) AS cover
                  FROM (SELECT substr(p.taken_at, 1, 7) AS month, COUNT(*) AS count, MAX(p.taken_at) AS latest
                          FROM photos p {flags_join}
                         WHERE p.taken_at IS NOT NULL AND {vis} AND {live}
                         GROUP BY substr(p.taken_at, 1, 7)) m
                 ORDER BY m.latest DESC"""):
        months[r["month"]] = {"key": r["month"], "title": r["month"].replace("-", "."),
                              "count": r["count"], "cover": r["cover"], "liked_at": None}
    # 좋아요 표지가 있는 달은 좋아요 사진 중 가장 최근 것으로 표지를 바꿉니다 (연도 표지에도 쓰도록 촬영일을 기억)
    for r in conn.execute(
            f"""SELECT substr(p.taken_at, 1, 7) AS month, p.id, p.taken_at
                  FROM photo_flags fl CROSS JOIN photos p ON p.sha256 = fl.sha256
                 WHERE COALESCE(fl.liked, 0) <> 0 AND p.taken_at IS NOT NULL AND {vis} AND {live}
                 ORDER BY p.taken_at DESC, p.id DESC"""):
        a = months.get(r["month"])
        if a is not None and a["liked_at"] is None:
            a["cover"], a["liked_at"] = r["id"], r["taken_at"]
    years = {}
    for a in months.values():
        year = a["key"][:4]
        y = years.setdefault(year, {"key": year, "title": year, "count": 0, "cover": a["cover"], "liked_at": None})
        y["count"] += a["count"]
        if a["liked_at"] is not None and (y["liked_at"] is None or a["liked_at"] > y["liked_at"]):
            y["cover"], y["liked_at"] = a["cover"], a["liked_at"]
    return tuple([{k: v for k, v in a.items() if k != "liked_at"} for a in albums.values()] for albums in (years, months))


def _album_year(key):
    """날짜 앨범 키('2026' · '2026-12')의 연도. 숫자 네 자리가 아니면 None."""
    head = str(key or "")[:4]
    return int(head) if len(head) == 4 and head.isdigit() else None


def _photo_kind(format_, is_animated, name=""):
    """사진 종류: "gif"(움직이는 그림) · "video" · "image".
    MPO(iPhone 듀얼 카메라 JPEG)·ARW RAW 는 is_animated=1 이어도 정지 사진이라 image 입니다."""
    fmt = (format_ or "").strip().upper()
    ext = name.rsplit(".", 1)[-1].lower() if "." in (name or "") else ""
    if ext == "gif" or fmt == "GIF" or photo_burst.is_animated_image(fmt, is_animated):
        return "gif"
    return "image"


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

def _albums_data():
    """앨범 목록 (캐시된 dict 그대로). 권한이 없으면 (None, 거절 응답)."""
    if not photos._auth["is_authenticated"]():
        return None, photos._unauthorized()
    conn, cfg = photos._db()
    if conn is None:
        return {"years": [], "months": [], "topics": []}, None
    try:
        return _albums(conn, cfg), None
    finally:
        conn.close()


def _phone_date_albums(data):
    """아이폰 앱용 앨범 목록 — 2016년 미만의 연도·월 앨범을 뺍니다. 캐시된 원본을 바꾸지 않게 새 dict 로 돌려줍니다."""
    def keep(album):
        year = _album_year(album.get("key"))
        return year is None or year >= PHONE_MIN_ALBUM_YEAR
    return {"years": [a for a in data["years"] if keep(a)],
            "months": [a for a in data["months"] if keep(a)],
            "topics": data["topics"]}


@bp.route("/api/photos/albums")
def api_albums():
    data, denied = _albums_data()
    return denied or jsonify(data)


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
    token = request.headers.get(users.APP_SESSION_HEADER)
    g.phone_user = users.verify_app_session(token) if token else None
    if token and g.phone_user is None:
        return _login_required()
    g.device_widget = True
    return None


def _login_required():
    return jsonify({"error": "로그인이 필요합니다.", "code": "login_required"}), 401


def _phone_item(row):
    """앱 격자 한 칸. video · gif — 앱의 크게 보기가 GIF 는 원본을 받아 움직이게 보여 줄 수 있게 알려 줍니다"""
    return {"id": row["id"], "video": row["media_type"] == "video",
            "gif": row["media_type"] != "video" and _photo_kind(row["format"], row["is_animated"]) == "gif"}


@bp.route("/api/phone/albums")
def api_phone_albums():
    denied = _device_denied()
    if denied:
        return denied
    data, denied = _albums_data()
    if denied:
        return denied
    return jsonify(_phone_date_albums(data))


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
            year = _album_year(key)
            if year is not None and year < PHONE_MIN_ALBUM_YEAR:
                # 2016년 미만 연도·월 앨범은 아이폰 앱에서 빈 결과 (기존 응답 규격 그대로)
                return jsonify({"items": [], "total": 0, "page": page})
            where, params = "p.taken_at >= ? AND p.taken_at < ? AND substr(p.taken_at, 1, ?) = ?", [key, key + "~", len(key), key]
        else:
            return jsonify({"error": "kind 는 year · month · topic 이어야 합니다"}), 400
        where += f" AND {photos._visibility_clause()} AND {photos.LIVE_FILE_SQL}"
        total = conn.execute(f"SELECT COUNT(*) FROM photos p WHERE {where}", params).fetchone()[0]
        rows = conn.execute(
            f"""SELECT p.id, p.media_type, p.format, p.is_animated FROM photos p WHERE {where}
                ORDER BY p.taken_at IS NULL, p.taken_at DESC, p.id DESC LIMIT ? OFFSET ?""",
            [*params, per_page, (page - 1) * per_page]).fetchall()
        return jsonify({"total": total, "page": page, "items": [_phone_item(r) for r in rows]})
    finally:
        conn.close()


@bp.route("/api/phone/photos/search")
def api_phone_photo_search():
    """키워드 검색 (최신 촬영순). ?q=제주 바다&page=1&per_page=200 — 띄어 쓴 낱말이 모두 들어 있는 사진.
    앱에 로그인해야 합니다. 민감 사진은 관리자에게만 sensitive=true 로 나오고, 숨김 사진은 나오지 않습니다."""
    denied = _device_denied()
    if denied:
        return denied
    if g.phone_user is None:
        return _login_required()
    page = max(1, request.args.get("page", 1, type=int))
    per_page = min(PHONE_PAGE_MAX, max(1, request.args.get("per_page", 200, type=int)))
    words = (request.args.get("q") or "").split()[:SEARCH_WORDS_MAX]
    conn, _ = photos._db()
    if conn is None or not words:
        if conn is not None:
            conn.close()
        return jsonify({"items": [], "page": page})
    try:
        visible = f"NOT {photos.HIDDEN_SQL}" if g.phone_user["role"] == "admin" else photos._visibility_clause()
        where, params = [visible, photos.LIVE_FILE_SQL], []
        for word in words:
            clause, values = photos.keyword_where(word)
            where.append(clause)
            params += values
        # 대시보드 검색과 같이 촬영일 인덱스 순서로 읽고 전체 건수는 세지 않습니다 (전수 스캔이 몇 초 걸림)
        rows = conn.execute(
            f"""SELECT p.id, p.media_type, p.format, p.is_animated, {photos.SENSITIVE_SQL} AS sensitive
                FROM photos p WHERE {" AND ".join(where)}
                ORDER BY {photos.TAKEN_DESC_INDEX_ORDER} LIMIT ? OFFSET ?""",
            [*params, per_page, (page - 1) * per_page]).fetchall()
        return jsonify({"page": page, "items": [{**_phone_item(r), "sensitive": bool(r["sensitive"])} for r in rows]})
    finally:
        conn.close()


@bp.route("/api/phone/photos/<int:photo_id>/blurred")
def api_phone_photo_blurred(photo_id):
    """민감 사진의 흐린 미리보기 (앱에 관리자로 로그인한 경우만). 선명한 그림은 앱으로 보내지 않습니다."""
    denied = _device_denied()
    if denied:
        return denied
    if g.phone_user is None:
        return _login_required()
    conn, cfg = photos._db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        data = photos.blurred_preview(conn, cfg, photo_id) if g.phone_user["role"] == "admin" else None
    finally:
        conn.close()
    if data is None:
        return jsonify({"error": "not found"}), 404
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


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


@bp.route("/api/phone/photos/<int:photo_id>/raw")
def api_phone_photo_raw(photo_id):
    """기기 토큰으로 사진 원본 파일을 내려받습니다 (GIF 는 움직이는 원본 그대로 · 동영상도 원본).
    서버에서 정리하며 대신 남긴 대표 사진을 아이폰 보관함에 저장할 때 씁니다.
    볼 수 없는 사진(민감·숨김·허용 태그 밖)은 404, 원본이 있는 매체가 꺼져 있으면 404 입니다."""
    denied = _device_denied()
    if denied:
        return denied
    return photos.api_photo_download(photo_id)


@bp.route("/api/phone/photos/<int:photo_id>")
def api_phone_photo_detail(photo_id):
    """기기 토큰으로 사진 한 장의 속성 — 아이폰 앱의 '속성 보기' 시트가 씁니다.
    파일명 · 촬영일시 · 해상도 · 용량 · 파일 경로 · 형식/GIF 여부 · 태그 · 메모 · 좋아요 · 촬영 위치.
    권한은 앨범 목록과 같은 비관리자 기준입니다 — 민감·숨김·허용 태그 밖 사진과 살아 있는 파일이 없는 사진은 404."""
    denied = _device_denied()
    if denied:
        return denied
    conn, _ = photos._db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = photos._get_visible_photo(conn, photo_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        files = conn.execute(
            """SELECT f.file_name, f.rel_path, f.size_bytes, f.missing, m.name AS media
                 FROM photo_files f LEFT JOIN media m ON m.id = f.media_id
                WHERE f.photo_id = ? ORDER BY f.missing, f.id""", (photo_id,)).fetchall()
        live = [f for f in files if not f["missing"]]
        if not live:
            return jsonify({"error": "not found"}), 404
        main = live[0]
        name = main["file_name"] or (main["rel_path"] or "").rsplit("/", 1)[-1] or f"photo_{photo_id}"
        kind = _photo_kind(row["format"], row["is_animated"], name)
        if (row["media_type"] or "image") == "video":
            kind = "video"
        notes = photos._user_notes(conn, row["sha256"])
        tags = list(dict.fromkeys(r[0] for r in conn.execute(
            "SELECT tag FROM photo_tags WHERE sha256 = ? ORDER BY rowid", (row["sha256"],))))
        return jsonify({
            "id": photo_id,
            "filename": name,
            "rel_path": main["rel_path"],
            "media": main["media"],
            "taken_at": row["taken_at"],
            "width": row["width"],
            "height": row["height"],
            "size_bytes": main["size_bytes"] if main["size_bytes"] is not None else row["size_bytes"],
            "format": row["format"],
            "media_type": row["media_type"] or "image",
            "kind": kind,
            "is_gif": kind == "gif",
            "is_animated": bool(row["is_animated"]),
            "duration": row["duration"],
            "camera_model": row["camera_model"],
            "liked": bool(row["liked"]),
            "note": notes["note"],
            "tags": tags,
            "file_count": len(live),
            "files": [{"media": f["media"], "rel_path": f["rel_path"], "file_name": f["file_name"],
                       "size_bytes": f["size_bytes"]} for f in live],
            "gps_latitude": row["gps_latitude"],
            "gps_longitude": row["gps_longitude"],
        })
    finally:
        conn.close()


@bp.route("/api/phone/photos/<int:photo_id>/delete", methods=["POST"])
def api_phone_photo_delete(photo_id):
    """기기 토큰으로 사진을 서버 휴지통(.photo_trash)으로 옮깁니다 — 영구 삭제가 아니라 되돌릴 수 있는 정리함 이동입니다.
    웹 대시보드의 사진 삭제(/api/photos/bulk/delete)와 같은 pix.trash_files(reason='manual') 를 그대로 씁니다.
    민감·숨김·허용 태그 밖 사진은 404, 이미 정리된 사진은 409 already_missing,
    매체가 꺼져 있거나 파일이 없어 하나도 옮기지 못하면 409 입니다."""
    denied = _device_denied()
    if denied:
        return denied
    conn, cfg = photos._db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = photos._get_visible_photo(conn, photo_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        live_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM photo_files WHERE photo_id = ? AND missing = 0 ORDER BY id", (photo_id,))]
        if not live_ids:
            return jsonify({"error": "이미 정리된 사진입니다", "code": "already_missing"}), 409
        batch = pix.new_batch("manual")
        res = pix.trash_files(conn, cfg, live_ids, "manual", batch)
        skipped = [{"path": p, "reason": r} for p, r in res["skipped"]]
        if not res["moved"]:
            reason = res["skipped"][0][1] if res["skipped"] else "파일을 찾을 수 없습니다"
            code = ("media_unmounted" if reason == "매체가 연결되어 있지 않음"
                    else ("file_not_found" if reason == "파일이 없음" else "delete_failed"))
            return jsonify({"error": f"삭제하지 못했습니다: {reason}", "code": code, "skipped": skipped}), 409
        photos._invalidate_caches()
        _cache.clear()   # 앨범 목록·건수 캐시도 바로 비웁니다 (다음 조회에서 줄어든 건수)
        remaining = conn.execute(
            "SELECT COUNT(*) FROM photo_files WHERE photo_id = ? AND missing = 0", (photo_id,)).fetchone()[0]
        return jsonify({"success": True, "photo_id": photo_id, "batch": batch, "moved": res["moved"],
                        "deleted_photo_ids": [] if remaining else [photo_id], "skipped": skipped})
    finally:
        conn.close()


# ---------------------------------------------------------------- 아이폰 앱: 서버에서 정리한 사진

@bp.route("/api/phone/deleted")
def api_phone_deleted():
    """이 기기가 올린 사진 중 서버에서 정리(삭제)한 것. ?device_id=…  서버는 알려 주기만 하고 지우지 않습니다.

    items: [{asset_id, kept, kept_asset_ids, kept_photo_id, kept_kind, kept_filename, kept_size}]
      kept=false — 서버에 남은 사진이 없습니다 (직접 지운 사진).
      kept=true  — 비슷한 사진·HEIC 짝 등 대신 남긴 사진이 서버에 있습니다. kept_asset_ids 는 남긴 사진의 이 기기 asset 입니다.
      kept_photo_id — 서버에 살아 있는 대표(남긴) 사진의 photos.id. 아이폰이 GET /api/phone/photos/<id>/raw 로 원본을 받아
                      보관함에 저장할 수 있습니다. 지금 이 기기가 볼 수 없는 사진(민감·숨김 등)이거나 파일이 살아 있지 않으면 null.
      kept_kind — "gif" · "video" · "image" (kept_photo_id 가 없으면 null), kept_filename·kept_size 는 내려받기 표시용.
                      "gif" 는 .gif 확장자·GIF·움직이는 그림(MPO·ARW 같은 정지 사진은 is_animated=1 이어도 image).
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
            others = sorted((pid for pid, same in found if pid is None or not same), key=lambda pid: (pid is None, pid or 0))
            if not others:
                continue   # 같은 내용의 사본만 정리한 사진
            kept, kept_assets, media = False, set(), None
            for pid in others:
                state, keeper_sha, keeper_id = _keeper_state(conn, pid, sha)
                if state == "gone":
                    continue
                kept = True
                if keeper_sha:
                    kept_assets |= {r[0] for r in conn.execute(
                        "SELECT asset_id FROM phone_uploads WHERE device_id = ? AND sha256 = ?", (device_id, keeper_sha))}
                    if media is None:
                        media = _kept_media(conn, keeper_id)
            info = media or {"kept_photo_id": None, "kept_kind": None, "kept_filename": None, "kept_size": None}
            items += [{"asset_id": a, "kept": kept, "kept_asset_ids": sorted(kept_assets), **info}
                      for a in sorted(assets_by_sha[sha])]
        return jsonify({"items": items, "total": len(items)})
    finally:
        conn.close()


def _kept_media(conn, photo_id):
    """서버에 남은 대표 사진 — 아이폰이 원본을 내려받을 정보. 지금 이 기기가 볼 수 없거나(민감·숨김 등)
    살아 있는 파일(missing=0)이 없으면 None."""
    row = conn.execute(
        f"""SELECT p.id, p.is_animated, p.media_type, p.size_bytes, p.format,
                   f.file_name, f.rel_path, f.size_bytes AS file_size
              FROM photos p
              LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
              LEFT JOIN photo_files f ON f.photo_id = p.id AND f.missing = 0
             WHERE p.id = ? AND {photos._vis_join_clause('fl')}
             ORDER BY f.id LIMIT 1""", (photo_id,)).fetchone()
    if row is None or (row["file_name"] is None and row["rel_path"] is None):
        return None   # 볼 수 없거나 살아 있는 파일이 없음
    name = row["file_name"] or (row["rel_path"] or "").rsplit("/", 1)[-1] or f"photo_{row['id']}"
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    fmt = (row["format"] or "").strip().upper()
    # GIF·움직이는 그림은 원본을 그대로 받아야 애니메이션이 살아 있습니다.
    # MPO(iPhone 듀얼 카메라 JPEG)·ARW RAW 도 is_animated=1 이지만 정지 사진이라 photo_burst.is_animated_image 가 걸러 줍니다
    if ext == "gif" or fmt == "GIF" or photo_burst.is_animated_image(fmt, row["is_animated"]):
        kind = "gif"
    elif (row["media_type"] or "image") == "video":
        kind = "video"
    else:
        kind = "image"
    return {"kept_photo_id": row["id"], "kept_kind": kind, "kept_filename": name,
            "kept_size": row["file_size"] if row["file_size"] is not None else row["size_bytes"]}


def _keeper_state(conn, photo_id, origin_sha):
    """대신 남긴 사진을 따라갑니다. ("live", sha, photo_id) 서버에 있음 · ("gone", None, None) 그것도 지움 · ("unknown", None, None) 알 수 없음."""
    seen = set()
    for _ in range(KEEPER_HOPS):
        if photo_id is None:
            return "gone", None, None
        if photo_id in seen:
            return "unknown", None, None
        seen.add(photo_id)
        row = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (photo_id,)).fetchone()
        if row and row["sha256"] != origin_sha and phone_upload._sha_is_live(conn, row["sha256"]):
            return "live", row["sha256"], photo_id
        nexts = [r[0] for r in conn.execute(
            """SELECT DISTINCT kept_photo_id FROM photo_trash WHERE photo_id = ? AND restored_at IS NULL
               AND (kept_photo_id IS NULL OR kept_photo_id != photo_id)""", (photo_id,))]
        if not nexts:
            return "unknown", None, None   # 지운 기록이 없는데 파일이 안 보임 — 지운 것으로 단정하지 않습니다
        photo_id = next((n for n in nexts if n is not None), None)
    return "unknown", None, None
