# -*- coding: utf-8 -*-
"""🏠 /homepage — 대학 때(2005~2006) 운영하던 제로보드 홈페이지 복원

원본 폴더(config.json 의 `homepage.path`, 기본 /mnt/mypassport/Homepage)에는 PHP 소스·스킨·첨부파일만 있고
게시글이 들어 있던 MySQL 덤프는 없습니다. 그래서 첨부파일마다 게시글을 하나씩 되살리고,
새 글·댓글·방명록·메모·링크는 data/homepage.db (SQLite), 새 첨부파일은 data/homepage_files/ 에 저장합니다.

안전
  - 집 LAN 에서만 열립니다. 외부 IP 나 외부 도메인으로 들어오면 로그인했어도 404 입니다 (app._require_login).
  - 옛 PHP 는 실행하지도, 내려보내지도 않습니다 (SQL 인젝션·웹 파일 편집기·평문 DB 비밀번호가 들어 있음).
    원본 폴더에서 내보내는 것은 스킨 이미지, DB 에 등록된 첨부파일, 색상표(colorref.html)뿐입니다.
  - 원본 폴더는 읽기만 합니다.
  - 로그인은 대시보드 로그인 관문(app._require_login)이 맡습니다. 옛 메뉴의 [Private] 는 관리자만 봅니다.
  - 글쓰기·삭제는 관리자, 방명록과 댓글은 로그인한 사람 누구나 씁니다.
"""

import html
import re
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, Response, abort, redirect, render_template, request, send_file, session, url_for

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = PROJECT_ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from runtime_config import get_config_value  # noqa: E402

KST = timezone(timedelta(hours=9))
DB_PATH = PROJECT_ROOT / "data" / "homepage.db"
UPLOAD_DIR = PROJECT_ROOT / "data" / "homepage_files"
UPLOAD_PREFIX = "upload:"       # files.path 가 이것으로 시작하면 UPLOAD_DIR, 아니면 원본 bbs/data 기준
_root_override = None           # 테스트에서 임시 폴더로 바꿔 끼웁니다
PAGE_SIZE = 15
MAX_SUBJECT, MAX_TEXT = 200, 20_000
MAX_UPLOAD = 50 * 1024 * 1024   # 글 하나의 첨부(최대 2개) 합계

# 옛 main.html 의 메뉴 그대로: id → (이름, 관리자 전용, 스킨)
BOARDS = {
    "study": ("Study", False, "bbs"),
    "picture": ("Picture", False, "pictures2"),
    "friends": ("Friends", False, "pictures2"),
    "entertainment": ("Entertainment", False, "bbs"),
    "pds": ("PDS", False, "bbs"),
    "diary": ("Diary", True, "bbs"),
    "calendar": ("Calendar", True, "bbs"),
    "images": ("Images", True, "pictures2"),
    "etc": ("Memo(Long)", True, "bbs"),
}
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jfif": "image/jpeg", ".gif": "image/gif", ".png": "image/png"}
# 2005년 실행 파일은 안전을 확인할 수 없어 관리자만 내려받습니다
RISKY_SUFFIXES = {".exe", ".scr", ".bat", ".com", ".zip", ".bin"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY, board TEXT NOT NULL, subject TEXT NOT NULL, name TEXT NOT NULL,
    memo TEXT NOT NULL DEFAULT '', hit INTEGER NOT NULL DEFAULT 0, reg_date INTEGER NOT NULL,
    restored INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS posts_board ON posts (board, deleted, reg_date);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL, path TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL, size INTEGER NOT NULL, down INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL, name TEXT NOT NULL, memo TEXT NOT NULL, reg_date INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS guest (id INTEGER PRIMARY KEY, name TEXT NOT NULL, memo TEXT NOT NULL, reg_date INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS memo (id INTEGER PRIMARY KEY, name TEXT NOT NULL, memo TEXT NOT NULL, reg_date INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS link (keyword TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

bp = Blueprint("homepage", __name__, url_prefix="/homepage")
_auth = {"is_admin": lambda: False, "session_user": lambda: None}
_import_lock = threading.Lock()


def register_homepage_routes(app, is_admin, session_user):
    _auth["is_admin"] = is_admin
    _auth["session_user"] = session_user
    app.register_blueprint(bp)


def site_root() -> Path:
    return Path(_root_override or get_config_value("homepage.path") or "/mnt/mypassport/Homepage")


# ---------------------------------------------------------------- 저장소와 복원

def _connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _meta(conn, key, default=""):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def _set_meta(conn, key, value):
    conn.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


def _read_korean(path: Path) -> str:
    return path.read_bytes().decode("cp949", "replace")


def _clock_shift(files) -> int:
    """복사하면서 밀린 파일 시각(초). 제로보드는 이름이 겹친 첨부를 data/<게시판>/<올린 시각 epoch>/ 에 넣었으므로
    그 폴더 이름과 파일 시각의 차이로 알아냅니다 (지금 원본은 정확히 9시간 밀려 있음)."""
    diffs = sorted(round((p.stat().st_mtime - int(p.parent.name)) / 3600)
                   for p in files if re.fullmatch(r"\d{10}", p.parent.name))
    return diffs[len(diffs) // 2] * 3600 if diffs else 0


def import_site(conn):
    """첨부파일마다 게시글을 만듭니다. 같은 초에 올라온 두 파일은 한 글의 첨부 #1·#2 로 봅니다."""
    root = site_root()
    data = root / "bbs" / "data"
    if not data.is_dir():
        return False
    found = [(board, p) for board in BOARDS for p in sorted((data / board).rglob("*"))
             if p.is_file() and not p.is_symlink() and p.name.lower() != "thumbs.db"]
    shift = _clock_shift([p for _, p in found])
    groups = []
    for when, board, path in sorted((int(p.stat().st_mtime) - shift, b, p) for b, p in found):
        last = groups[-1] if groups else None
        if last and last[:2] == (when, board) and len(last[2]) < 2:
            last[2].append(path)
        else:
            groups.append((when, board, [path]))
    for when, board, paths in groups:
        post_id = conn.execute(
            "INSERT INTO posts (board, subject, name, reg_date, restored) VALUES (?, ?, '-', ?, 1)",
            (board, " / ".join(p.stem for p in paths), when)).lastrowid
        conn.executemany("INSERT INTO files (post_id, path, name, size) VALUES (?, ?, ?, ?)",
                         [(post_id, p.relative_to(data).as_posix(), p.name, p.stat().st_size) for p in paths])
    notice = root / "notice.html"
    if notice.is_file():
        match = re.search(r"<pre>(.*?)</pre>", _read_korean(notice), re.S | re.I)
        text = re.sub(r"<a\b.*?</a>", "", match.group(1) if match else "", flags=re.S | re.I)
        _set_meta(conn, "notice", html.unescape(re.sub(r"<[^>]+>", "", text)).strip())
    _set_meta(conn, "imported", int(time.time()))
    return True


def open_db():
    """DB 연결. 아직 복원하지 않았고 디스크가 연결돼 있으면 이때 한 번 복원합니다."""
    conn = _connect()
    try:
        conn.executescript(SCHEMA)
        if not _meta(conn, "imported"):
            with _import_lock, conn:
                conn.execute("BEGIN IMMEDIATE")
                if not _meta(conn, "imported"):
                    import_site(conn)
        return closing(conn)
    except BaseException:
        conn.close()
        raise


# ---------------------------------------------------------------- 공통

def _admin():
    return bool(_auth["is_admin"]())


def _user_name():
    user = _auth["session_user"]() or {}
    return user.get("display_name") or user.get("username") or "Guest"


def _page(name, conn, status=200, **values):
    return render_template(f"homepage/{name}.html", boards=BOARDS, admin=_admin(), user=_user_name(),
                           counter=_meta(conn, "counter", "0"), **values), status


def _message(text, status, back=None):
    with open_db() as conn:
        return _page("message", conn, status, text=text, back=back or url_for("homepage.main"))


def _denied():
    return _message("접근 권한이 없습니다.\n어드민만 접근할 수 있습니다.", 403)


def _form(name, limit):
    return (request.form.get(name) or "").replace("\r\n", "\n").strip()[:limit]


def _board_or_404(board):
    if board not in BOARDS:
        abort(404)
    return BOARDS[board]


def _can_read(board):
    return board in BOARDS and (_admin() or not BOARDS[board][1])


def _post_or_404(conn, post_id):
    row = conn.execute("SELECT * FROM posts WHERE id = ? AND deleted = 0", (post_id,)).fetchone()
    return row or abort(404)


@bp.app_template_filter("hp_date")
def _format_date(epoch, with_time=False):
    return datetime.fromtimestamp(int(epoch), KST).strftime("%Y-%m-%d %H:%M:%S" if with_time else "%Y-%m-%d")


@bp.app_template_filter("hp_size")
def _format_size(size):
    return f"{size / 1048576:.1f} MB" if size >= 1048576 else f"{size / 1024:.1f} KB"


def _is_image(name):
    return Path(name).suffix.lower() in IMAGE_TYPES


# ---------------------------------------------------------------- 화면

@bp.get("/")
def main():
    with open_db() as conn:
        if not session.get("homepage_counted"):     # 로그인 한 번에 한 번만 셉니다
            session["homepage_counted"] = True
            with conn:
                conn.execute("INSERT INTO meta VALUES ('counter', '1') "
                             "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1")
        return _page("main", conn, notice=_meta(conn, "notice"), imported=_meta(conn, "imported"))


@bp.get("/board/<board>")
def board_list(board):
    title, _, skin = _board_or_404(board)
    if not _can_read(board):
        return _denied()
    keyword = (request.args.get("keyword") or "").strip()[:100]
    where, args = "board = ? AND deleted = 0", [board]
    if keyword:
        like = "%" + re.sub(r"([\\%_])", r"\\\1", keyword) + "%"
        where += " AND (subject LIKE ? ESCAPE '\\' OR memo LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\')"
        args += [like] * 3
    with open_db() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM posts WHERE {where}", args).fetchone()[0]
        pages = max(1, -(-total // PAGE_SIZE))
        page = min(max(request.args.get("page", 1, type=int), 1), pages)
        offset = (page - 1) * PAGE_SIZE
        rows = [dict(r) for r in conn.execute(
            f"SELECT *, (SELECT COUNT(*) FROM comments c WHERE c.post_id = posts.id) AS comments "
            f"FROM posts WHERE {where} ORDER BY reg_date DESC, id DESC LIMIT ? OFFSET ?", (*args, PAGE_SIZE, offset))]
        for index, row in enumerate(rows):
            row["number"] = total - offset - index
            names = conn.execute("SELECT id, name FROM files WHERE post_id = ? ORDER BY id", (row["id"],)).fetchall()
            row["thumb"] = next((f["id"] for f in names if _is_image(f["name"])), None)
        return _page("board", conn, board=board, title=title, skin=skin, rows=rows, page=page, pages=pages, keyword=keyword)


@bp.get("/view/<int:post_id>")
def view(post_id):
    with open_db() as conn:
        post = _post_or_404(conn, post_id)
        board = post["board"]
        if not _can_read(board):
            return _denied()
        with conn:
            conn.execute("UPDATE posts SET hit = hit + 1 WHERE id = ?", (post_id,))
        files = [dict(f, image=_is_image(f["name"]), locked=_locked(f["name"]))
                 for f in conn.execute("SELECT * FROM files WHERE post_id = ? ORDER BY id", (post_id,))]
        comments = conn.execute("SELECT * FROM comments WHERE post_id = ? ORDER BY id", (post_id,)).fetchall()
        key = (board, post["reg_date"], post_id)
        newer = conn.execute("SELECT id, subject FROM posts WHERE board = ? AND deleted = 0 AND (reg_date, id) > (?, ?) "
                             "ORDER BY reg_date, id LIMIT 1", key).fetchone()
        older = conn.execute("SELECT id, subject FROM posts WHERE board = ? AND deleted = 0 AND (reg_date, id) < (?, ?) "
                             "ORDER BY reg_date DESC, id DESC LIMIT 1", key).fetchone()
        return _page("view", conn, post=post, hit=post["hit"] + 1, files=files, comments=comments, newer=newer, older=older,
                     board=board, title=BOARDS[board][0], skin=BOARDS[board][2])


@bp.route("/write/<board>", methods=["GET", "POST"])
def write(board):
    title, _, skin = _board_or_404(board)
    if not _admin():
        return _denied()
    if request.method == "POST":
        back = url_for("homepage.write", board=board)
        if (request.content_length or 0) > MAX_UPLOAD:
            return _message("첨부파일은 합쳐서 50 MB까지 올릴 수 있습니다.", 413, back)
        subject, memo = _form("subject", MAX_SUBJECT), _form("memo", MAX_TEXT)
        uploads = [f for f in request.files.getlist("file") if f.filename][:2]      # 제로보드처럼 2개까지
        if not subject or not (memo or uploads):
            return _message("제목과 내용을 모두 채워주십시오.", 400, back)
        with open_db() as conn, conn:
            post_id = conn.execute("INSERT INTO posts (board, subject, name, memo, reg_date) VALUES (?, ?, ?, ?, ?)",
                                   (board, subject, _user_name(), memo, int(time.time()))).lastrowid
            for upload in uploads:
                UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
                stored = UPLOAD_DIR / uuid.uuid4().hex      # 올린 이름은 DB 에만 두고 경로로 쓰지 않습니다
                upload.save(stored)
                name = re.split(r"[\\/]", upload.filename)[-1][-200:]
                conn.execute("INSERT INTO files (post_id, path, name, size) VALUES (?, ?, ?, ?)",
                             (post_id, UPLOAD_PREFIX + stored.name, name, stored.stat().st_size))
        return redirect(url_for("homepage.view", post_id=post_id))
    with open_db() as conn:
        return _page("write", conn, board=board, title=title, skin=skin)


@bp.post("/view/<int:post_id>/delete")
def delete_post(post_id):
    if not _admin():
        return _denied()
    with open_db() as conn, conn:
        board = _post_or_404(conn, post_id)["board"]
        conn.execute("UPDATE posts SET deleted = 1 WHERE id = ?", (post_id,))   # 숨기기만 합니다. 원본 파일은 그대로
    return redirect(url_for("homepage.board_list", board=board))


@bp.post("/view/<int:post_id>/comment")
def add_comment(post_id):
    memo = _form("memo", 2000)
    with open_db() as conn:
        if not _can_read(_post_or_404(conn, post_id)["board"]):
            return _denied()
        if memo:
            with conn:
                conn.execute("INSERT INTO comments (post_id, name, memo, reg_date) VALUES (?, ?, ?, ?)",
                             (post_id, _user_name(), memo, int(time.time())))
    return redirect(url_for("homepage.view", post_id=post_id))


@bp.post("/comment/<int:comment_id>/delete")
def delete_comment(comment_id):
    if not _admin():
        return _denied()
    with open_db() as conn, conn:
        row = conn.execute("SELECT post_id FROM comments WHERE id = ?", (comment_id,)).fetchone() or abort(404)
        conn.execute("DELETE FROM comments WHERE id = ?", (comment_id,))
    return redirect(url_for("homepage.view", post_id=row["post_id"]))


# 방명록(guest)과 메모(memo)는 모양이 같습니다. 메모는 관리자만 보고 씁니다.
@bp.route("/<any(guest, memo):kind>", methods=["GET", "POST"])
def notes(kind):
    if kind == "memo" and not _admin():
        return _denied()
    if request.method == "POST":
        text = _form("memo", 5000)
        if text:
            with open_db() as conn, conn:
                conn.execute(f"INSERT INTO {kind} (name, memo, reg_date) VALUES (?, ?, ?)",
                             (_user_name(), text, int(time.time())))
        return redirect(url_for("homepage.notes", kind=kind))
    with open_db() as conn:
        rows = conn.execute(f"SELECT * FROM {kind} ORDER BY id DESC LIMIT 500").fetchall()
        return _page("notes", conn, kind=kind, rows=rows)


@bp.post("/<any(guest, memo):kind>/<int:row_id>/delete")
def delete_note(kind, row_id):
    if not _admin():
        return _denied()
    with open_db() as conn, conn:
        conn.execute(f"DELETE FROM {kind} WHERE id = ?", (row_id,))
    return redirect(url_for("homepage.notes", kind=kind))


@bp.route("/link", methods=["GET", "POST"])
def links():
    if not _admin():
        return _denied()
    back = url_for("homepage.links")
    with open_db() as conn:
        if request.method == "POST":
            keyword = _form("keyword", 50)
            if request.form.get("delete"):
                with conn:
                    conn.execute("DELETE FROM link WHERE keyword = ?", (keyword,))
                return redirect(back)
            title, url = _form("title", 200), _form("url", 2000)
            if not (keyword and title and url):
                return _message("빈 칸 없이 모두 채워주십시오.", 400, back)
            if not re.match(r"https?://", url, re.I):
                return _message("URL은 http:// 또는 https:// 로 시작해야 합니다.", 400, back)
            with conn:
                conn.execute("INSERT OR REPLACE INTO link VALUES (?, ?, ?)", (keyword, title, url))
            return redirect(back)
        keyword = (request.args.get("keyword") or "").strip()
        if keyword:     # 키워드로 바로 이동하던 Quick Link
            row = conn.execute("SELECT url FROM link WHERE keyword = ?", (keyword,)).fetchone()
            return redirect(row["url"]) if row else _message("등록되지 않은 키워드입니다.", 404, back)
        return _page("link", conn, rows=conn.execute("SELECT * FROM link ORDER BY keyword").fetchall())


@bp.get("/etc")
def etc():
    if not _admin():
        return _denied()
    with open_db() as conn:
        return _page("etc", conn)


@bp.get("/etc/mp3")
def mp3_list():
    if not _admin():
        return _denied()
    path = site_root() / "mp3_list.txt"
    if not path.is_file():
        return _message("원본 디스크가 연결되어 있지 않습니다.", 503)
    groups = {}
    for line in _read_korean(path).splitlines():
        folder, _, name = line.strip().rpartition("/")
        if name:
            groups.setdefault(folder.rpartition("/")[2], []).append(name)
    with open_db() as conn:
        return _page("mp3", conn, groups=groups, total=sum(map(len, groups.values())))


@bp.get("/etc/colorref")
def colorref():
    if not _admin():
        return _denied()
    path = site_root() / "colorref.html"
    if not path.is_file():
        return _message("원본 디스크가 연결되어 있지 않습니다.", 503)
    return Response(_read_korean(path), mimetype="text/html")


# ---------------------------------------------------------------- 파일

def _locked(name):
    return Path(name).suffix.lower() in RISKY_SUFFIXES and not _admin()


def _inside(base: Path, relative: str) -> Path:
    path = (base / relative).resolve()
    if not path.is_relative_to(base.resolve()) or not path.is_file():
        abort(404)
    return path


@bp.get("/file/<int:file_id>")
def file(file_id):
    with open_db() as conn:
        row = conn.execute("SELECT f.*, p.board FROM files f JOIN posts p ON p.id = f.post_id "
                           "WHERE f.id = ? AND p.deleted = 0", (file_id,)).fetchone() or abort(404)
        if not _can_read(row["board"]) or _locked(row["name"]):
            return _denied()
        if row["path"].startswith(UPLOAD_PREFIX):
            path = _inside(UPLOAD_DIR, row["path"][len(UPLOAD_PREFIX):])
        else:
            path = _inside(site_root() / "bbs" / "data", row["path"])
        mimetype = IMAGE_TYPES.get(Path(row["name"]).suffix.lower())
        inline = bool(mimetype) and not request.args.get("download")
        if not inline:
            with conn:
                conn.execute("UPDATE files SET down = down + 1 WHERE id = ?", (file_id,))
    return send_file(path, mimetype=mimetype or "application/octet-stream", as_attachment=not inline,
                     download_name=row["name"], max_age=86400 if inline else 0)


@bp.get("/skin/<path:name>")
def skin_image(name):
    if Path(name).suffix.lower() not in IMAGE_TYPES:
        abort(404)
    path = _inside(site_root() / "bbs" / "skin", name)
    if path.suffix.lower() not in IMAGE_TYPES:
        abort(404)
    return send_file(path, mimetype=IMAGE_TYPES[path.suffix.lower()], max_age=30 * 86400)
