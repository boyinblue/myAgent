# -*- coding: utf-8 -*-
"""📧 메일 탭 API — Data 디스크의 Mails 폴더에 모아 둔 .eml 을 보여 주고, 관리자가 지울 수 있습니다 (관리자 전용).

라우트
  GET    /api/mails?q=&folder=&year=&date=&attach=1&page=   목록 + 폴더·연도별 개수 + 색인 상태 (date=YYYY-MM-DD: 날짜 페이지용)
  GET    /api/mails/<id>?images=1                     본문·첨부 목록 (images=1 이면 외부 이미지 허용)
  GET    /api/mails/<id>/part/<n>[?inline=1]          첨부 내려받기 / 본문 안 이미지
  DELETE /api/mails/<id>                             메일 삭제 (관리자 전용 · 같은 내용의 사본 파일까지)

동작
  - 폴더는 config.json 의 `mails.path`, 없으면 `photo_index.media` 디스크의 `Mails` 입니다.
  - 목록·검색용 색인은 `.runtime/mails.db` 입니다. 지워도 다음에 메일 탭을 열 때 다시 만듭니다.
    크기·mtime·ctime 이 바뀐 파일만 다시 읽으므로, 복사 중이던 메일도 복사가 끝나면 바로잡힙니다.
  - 원본 메일은 고치지 않습니다. 같은 내용의 파일이 여러 폴더에 있으면 목록에는 한 번만 나옵니다.
  - 삭제는 지운 메일과 같은 내용(sha256)의 `.eml` 파일과 색인 행을 모두 지우고, 그 해시를
    `deleted_mails` 에 남겨 두어 폴더를 다시 훑어도(파일이 다시 나타나도) 목록에 살아나지 않게 합니다.

안전
  - 메일 HTML 은 여기서 스크립트·폼·외부 참조를 걷어 내고, 화면은 스크립트를 막은 iframe(sandbox)에
    넣습니다. 발신자가 열람을 알 수 있는 외부 이미지는 사용자가 누를 때만 불러옵니다.
"""

import base64
import binascii
import email
import hashlib
import html
import os
import quopri
import re
import sqlite3
import stat
import sys
import threading
import time
import unicodedata
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email._policybase import Compat32
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, unquote

from bs4 import BeautifulSoup
from bs4.element import PreformattedString
from flask import Blueprint, Response, jsonify, request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = PROJECT_ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from runtime_config import get_config_value  # noqa: E402

ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
KST = timezone(timedelta(hours=9))
PAGE_SIZE = 50
SYNC_INTERVAL_SECONDS = 30      # 탭을 보는 동안 폴더를 다시 훑는 최소 간격
MAX_INDEX_TEXT = 200_000        # 메일 하나에서 검색용으로 담아 두는 글자 수
SCHEMA_VERSION = 1

bp = Blueprint("mails", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}
DB_PATH = PROJECT_ROOT / ".runtime" / "mails.db"
_root_override = None           # 테스트에서 임시 폴더로 바꿔 끼웁니다

_sync_lock = threading.Lock()
_index_lock = threading.RLock()  # 색인·삭제가 서로 엇갈리지 않게 (지우는 중에 색인이 다시 넣지 않도록)
_state = {"running": False, "done": 0, "total": 0, "last": 0.0, "error": ""}


def register_mail_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)


def mails_root() -> Path:
    if _root_override is not None:
        return Path(_root_override)
    configured = get_config_value("mails.path")
    if configured:
        return Path(configured)
    roots = [Path(m["path"]) / "Mails" for m in get_config_value("photo_index.media", []) or [] if m.get("path")]
    return next((r for r in roots if r.is_dir()), roots[0] if roots else Path("/mnt/data1/Mails"))


# ---------------------------------------------------------------- 글자 읽기

_KOREAN = {"euc-kr", "euc_kr", "euckr", "ks_c_5601-1987", "ks_c_5601", "ksc5601", "ksc_5601", "ks_c_5601-1989",
           "x-windows-949", "ms949", "cp949", "windows-949"}
# 옛 메일은 한글을 넣고도 이 값으로 적는 일이 흔해, 적힌 대로 믿지 않습니다
_UNRELIABLE = {"", "us-ascii", "ascii", "iso-8859-1", "latin1", "latin-1", "windows-1252", "cp1252",
               "unknown-8bit", "x-unknown", "default", "default_charset"}


def decode_bytes(raw: bytes, charset=None) -> str:
    name = str(charset or "").strip().strip("\"'").lower()
    if name in _KOREAN:
        name = "cp949"
    trusted = "" if name in _UNRELIABLE else name
    for candidate in (trusted, "utf-8", "cp949"):
        if not candidate:
            continue
        try:
            return raw.decode(candidate)
        except (LookupError, UnicodeError):
            continue
    try:
        return raw.decode(trusted or "cp949", "replace")
    except (LookupError, UnicodeError):
        return raw.decode("cp949", "replace")


class _RawPolicy(Compat32):
    """헤더의 인코딩 안 된 한글 바이트가 '?'로 뭉개지지 않게 원래 값(surrogateescape)을 그대로 돌려줍니다."""

    def header_fetch_parse(self, name, value):
        return value


_POLICY = _RawPolicy()
_ENCODED_WORD = re.compile(r"=\?([^?\s]+)\?([bBqQ])\?(.*?)\?=", re.S)


def _raw_bytes(text) -> bytes:
    return str(text or "").encode("utf-8", "surrogateescape")


def _encoded_word_bytes(kind, data) -> bytes:
    raw = _raw_bytes(data)
    if kind in "qQ":
        return quopri.decodestring(raw, header=True)
    raw = re.sub(rb"[^A-Za-z0-9+/]", b"", raw)
    try:
        return base64.b64decode(raw + b"=" * (-len(raw) % 4))
    except (binascii.Error, ValueError):
        return base64.b64decode(raw[:len(raw) // 4 * 4])


def decode_header_text(value) -> str:
    """=?charset?B?..?= 와 인코딩 없이 들어간 한글이 섞인 헤더를 사람이 읽는 글자로 바꿉니다."""
    text = str(value or "")
    out, pos, pending, pending_charset = [], 0, b"", None

    def flush():
        nonlocal pending, pending_charset
        if pending:
            out.append(decode_bytes(pending, pending_charset))
        pending, pending_charset = b"", None

    for match in _ENCODED_WORD.finditer(text):
        between = text[pos:match.start()]
        charset = match.group(1).split("*")[0].lower()
        # 한 글자가 두 조각에 걸쳐 잘린 제목이 있어, 이어진 같은 문자집합은 바이트째 붙여서 풉니다
        if between.strip() or (pending and charset != pending_charset):
            flush()
        if between.strip():
            out.append(decode_bytes(_raw_bytes(between)))
        pending += _encoded_word_bytes(match.group(2), match.group(3))
        pending_charset = charset
        pos = match.end()
    flush()
    out.append(decode_bytes(_raw_bytes(text[pos:])))
    return unicodedata.normalize("NFC", re.sub(r"\s+", " ", "".join(out))).strip()


def decode_addresses(value):
    """[{name, addr}] — 주소를 먼저 나누고 이름을 풀어야 이름 속 쉼표에 갈라지지 않습니다."""
    text = re.sub(r"[\r\n]+\s*", " ", str(value or ""))
    if not text.strip():
        return []
    people = [{"name": decode_header_text(name), "addr": decode_header_text(addr)}
              for name, addr in getaddresses([text], strict=False) if name or addr]
    return people or [{"name": decode_header_text(text), "addr": ""}]


# ---------------------------------------------------------------- 메일 나누기

def _part_name(part) -> str:
    try:
        name = part.get_filename()
    except Exception:
        name = None
    return decode_header_text(name).replace("/", "_").replace("\\", "_") if name else ""


def _part_text(part) -> str:
    payload = part.get_payload(decode=True) or b""
    try:
        charset = part.get_content_charset()
    except Exception:
        charset = None
    return decode_bytes(payload, charset)


def split_message(message):
    """(본문 조각 [(kind, text)], 첨부 [part]) — 첨부 순서가 /part/<n> 의 번호입니다."""
    attachments = []

    def walk(part):
        ctype = part.get_content_type()
        if ctype == "message/rfc822":
            attachments.append(part)
            return []
        if part.is_multipart():
            children = [walk(child) for child in part.get_payload()]
            if ctype == "multipart/alternative":
                rich = [c for c in children if any(kind == "html" for kind, _ in c)]
                filled = rich or [c for c in children if c]
                return filled[-1] if filled else []
            return [block for child in children for block in child]
        disposition = str(part.get("content-disposition") or "").strip().lower()
        if ctype in ("text/plain", "text/html") and not disposition.startswith("attachment") and not _part_name(part):
            text = _part_text(part)
            return [("html" if ctype == "text/html" else "text", text)] if text.strip() else []
        attachments.append(part)
        return []

    return walk(message), attachments


def _part_bytes(part) -> bytes:
    if part.get_content_type() == "message/rfc822":
        inner = part.get_payload()
        if isinstance(inner, list) and inner:
            return inner[0].as_bytes(policy=_POLICY)
        return _raw_bytes(inner)
    return part.get_payload(decode=True) or b""


def _attachment_name(part, index) -> str:
    name = _part_name(part)
    if name:
        return name
    ctype = part.get_content_type()
    if ctype == "message/rfc822":
        return f"전달된 메일 {index + 1}.eml"
    ext = {"image/jpeg": ".jpg", "image/pjpeg": ".jpg", "image/gif": ".gif", "image/png": ".png",
           "text/html": ".html", "text/plain": ".txt"}.get(ctype, "")
    return f"첨부 {index + 1}{ext}"


def _content_id(part) -> str:
    return str(part.get("content-id") or "").strip().strip("<>").strip()


def html_to_text(source: str) -> str:
    text = re.sub(r"(?is)<(style|script|title)\b.*?</\1\s*>|<!--.*?-->", " ", source)
    text = re.sub(r"(?s)<[^>]*>", " ", text)
    return html.unescape(text)


def _mail_date(message, name, mtime) -> str:
    """받은 시각(KST). Date 헤더가 없거나 이상하면 파일 이름 앞의 YYYYMMDD_HHMM, 그것도 없으면 mtime."""
    try:
        parsed = parsedate_to_datetime(str(message.get("date") or "").strip())
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(KST)
        if 1990 <= parsed.year <= datetime.now().year + 1:
            return parsed.strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, IndexError, OverflowError):
        pass
    match = re.match(r"(\d{8})_(\d{4})", name)
    if match:
        try:
            return datetime.strptime("".join(match.groups()), "%Y%m%d%H%M").strftime("%Y-%m-%d %H:%M")
        except ValueError:
            pass
    return datetime.fromtimestamp(mtime, KST).strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------- 색인

def _connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not DB_PATH.exists():
        os.close(os.open(DB_PATH, os.O_CREAT | os.O_RDWR, 0o600))   # 메일 내용이 들어 있어 본인만 읽습니다
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        conn.executescript(f"""
            BEGIN IMMEDIATE;
            DROP TABLE IF EXISTS mails;
            CREATE TABLE mails (
                id TEXT PRIMARY KEY, path BLOB NOT NULL, stamp TEXT NOT NULL, hash TEXT NOT NULL,
                folder TEXT NOT NULL, date TEXT NOT NULL, subject TEXT NOT NULL,
                from_name TEXT NOT NULL, from_addr TEXT NOT NULL, to_text TEXT NOT NULL,
                snippet TEXT NOT NULL, attachments INTEGER NOT NULL, search TEXT NOT NULL);
            CREATE INDEX idx_mails_date ON mails(date DESC);
            CREATE INDEX idx_mails_hash ON mails(hash);
            PRAGMA user_version = {SCHEMA_VERSION};
            COMMIT;
        """)
    # 관리자가 지운 메일의 내용 해시 — 다시 훑어도 목록에 되살리지 않습니다 (색인을 다시 만들어도 남습니다)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deleted_mails'").fetchone():
        with conn:
            conn.execute("CREATE TABLE deleted_mails (hash TEXT PRIMARY KEY, deleted_at TEXT NOT NULL, subject TEXT NOT NULL)")
    return conn


def _index_row(rel: bytes, stamp: str, raw: bytes, mtime: float) -> tuple:
    message = email.message_from_bytes(raw, policy=_POLICY)
    blocks, attachments = split_message(message)
    body = "\n".join(html_to_text(text) if kind == "html" else text for kind, text in blocks)
    body = unicodedata.normalize("NFC", re.sub(r"\s+", " ", body)).strip()[:MAX_INDEX_TEXT]
    markup = "".join(text for kind, text in blocks if kind == "html")
    # 본문에 그림으로 박힌 파일은 첨부로 세지 않습니다
    files = [_attachment_name(p, i) for i, p in enumerate(attachments)
             if not (_content_id(p) and "cid:" + _content_id(p) in markup)]
    path = Path(os.fsdecode(rel))
    sender = (decode_addresses(message.get("from")) or [{"name": "", "addr": ""}])[0]
    to_text = ", ".join(p["name"] or p["addr"] for p in decode_addresses(message.get("to")))
    subject = decode_header_text(message.get("subject"))
    folder = "" if str(path.parent) == "." else unicodedata.normalize("NFC", os.fsencode(path.parent).decode("utf-8", "replace"))
    search = "\n".join([subject, sender["name"], sender["addr"], to_text, *files, body])
    return (hashlib.sha1(rel).hexdigest()[:20], rel, stamp, hashlib.sha256(raw).hexdigest(), folder,
            _mail_date(message, path.name, mtime), subject, sender["name"], sender["addr"], to_text,
            body[:160], len(files), search)


def _scan(root: Path) -> dict:
    """{상대 경로(bytes): (stamp, mtime)}. 폴더를 하나라도 못 읽으면 OSError — 색인을 잘못 지우지 않게."""
    def fail(exc):
        raise exc

    found = {}
    base = os.fsencode(root)
    for folder, _dirs, names in os.walk(base, onerror=fail):
        for name in names:
            if not name.lower().endswith(b".eml"):
                continue
            path = os.path.join(folder, name)
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                found[os.path.relpath(path, base)] = (f"{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}", info.st_mtime)
    return found


def sync_index():
    """폴더와 색인을 맞춥니다. 새로 생기거나 바뀐 메일만 읽습니다."""
    root = mails_root()
    if not root.is_dir():
        return   # 디스크가 빠져 있을 때: 색인은 그대로 둡니다
    with _index_lock:
        found = _scan(root)
        with closing(_connect()) as conn:
            blocked = {r["hash"] for r in conn.execute("SELECT hash FROM deleted_mails")}
            known = {bytes(r["path"]): r["stamp"] for r in conn.execute("SELECT path, stamp FROM mails")}
            todo = [rel for rel, (stamp, _) in found.items() if known.get(rel) != stamp]
            _state.update(done=0, total=len(todo))
            with conn:
                conn.executemany("DELETE FROM mails WHERE path = ?", [(rel,) for rel in known if rel not in found])
            for start in range(0, len(todo), 50):
                rows = []
                for rel in todo[start:start + 50]:
                    stamp, mtime = found[rel]
                    try:
                        with open(os.path.join(os.fsencode(root), rel), "rb") as f:
                            row = _index_row(rel, stamp, f.read(), mtime)
                    except Exception as exc:   # 메일 하나가 깨졌다고 나머지를 못 보면 안 됩니다
                        print(f"[mails] 색인하지 못한 메일 1건: {type(exc).__name__}")
                        _state["done"] += 1
                        continue
                    _state["done"] += 1
                    if row[3] in blocked:
                        continue   # 관리자가 지운 메일과 같은 내용은 다시 넣지 않습니다
                    rows.append(row)
                with conn:
                    conn.executemany("INSERT OR REPLACE INTO mails VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)


def _run_sync():
    try:
        sync_index()
        _state["error"] = ""
    except Exception as exc:
        print(f"[mails] 색인 실패: {type(exc).__name__}: {exc}")
        _state["error"] = "메일 폴더를 읽지 못했습니다. 잠시 뒤 다시 시도합니다."
    finally:
        _state.update(running=False, last=time.monotonic())


def start_sync():
    with _sync_lock:
        if _state["running"] or (_state["last"] and time.monotonic() - _state["last"] < SYNC_INTERVAL_SECONDS):
            return
        _state.update(running=True, done=0, total=0)
    threading.Thread(target=_run_sync, name="mails-index", daemon=True).start()


# ---------------------------------------------------------------- 본문 정리

_DROP_TAGS = ["script", "iframe", "frame", "frameset", "object", "embed", "applet", "meta", "base", "link",
              "title", "svg", "math", "video", "audio", "source", "noscript", "template"]
_BODY_ATTRS = ("bgcolor", "text", "style", "background")


def clean_html(source: str, inline_urls: dict, allow_remote: bool):
    """(iframe 에 넣을 HTML 문서, 막아 둔 외부 이미지가 있는지)."""
    soup = BeautifulSoup(source, "html.parser")
    blocked = False
    for node in soup.find_all(string=lambda s: isinstance(s, PreformattedString)):
        node.extract()   # 주석·doctype
    for tag in soup.find_all(_DROP_TAGS):
        tag.decompose()

    def image_url(value):
        nonlocal blocked
        value = str(value or "").strip()
        low = value.lower()
        if low.startswith("cid:"):
            return inline_urls.get(value[4:]) or inline_urls.get(unquote(value[4:]))
        if low.startswith("data:image/"):
            return value
        if low.startswith("//"):
            value, low = "https:" + value, "https:" + low
        if low.startswith(("http://", "https://")):
            if allow_remote:
                return re.sub(r"(?i)^http://", "https://", value)   # 대시보드는 https 이미지만 허용합니다
            blocked = True
            return None
        return inline_urls.get(value)   # Content-Location 으로 가리킨 그림

    for tag in soup.find_all(True):
        for name in list(tag.attrs):
            low = name.lower()
            if low.startswith("on") or low in ("srcset", "action", "formaction", "ping", "id", "target", "http-equiv"):
                del tag.attrs[name]
            elif low in ("src", "background", "lowsrc", "dynsrc"):
                url = image_url(tag.attrs[name]) if low in ("src", "background") else None
                if url:
                    tag.attrs[name] = url
                else:
                    del tag.attrs[name]
            elif low == "href":
                if not re.match(r"(?i)\s*(https?://|mailto:)", str(tag.attrs[name] or "")):
                    del tag.attrs[name]
                else:
                    tag.attrs.update(target="_blank", rel="noopener noreferrer")
            elif low == "style" and not allow_remote and re.search(r"(?i)url\(\s*['\"]?(https?:)?//", str(tag.attrs[name])):
                blocked = True   # 실제 차단은 아래 CSP 가 합니다
    first_body = soup.find("body")
    body_attrs = {k: v for k, v in (first_body.attrs if first_body else {}).items() if k in _BODY_ATTRS}
    for tag in soup.find_all(["html", "head", "body", "form"]):
        tag.unwrap()
    attrs = "".join(f' {k}="{html.escape(str(v), quote=True)}"' for k, v in body_attrs.items())
    images = "'self' data:" + (" https:" if allow_remote else "")
    document = (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src {images}; style-src \'unsafe-inline\'">'
        '<meta name="referrer" content="no-referrer"><meta name="viewport" content="width=device-width">'
        '<style>body{margin:12px;background:#fff;color:#111;font:14px/1.6 sans-serif;overflow-wrap:anywhere}'
        'img{max-width:100%;height:auto}</style>'
        f"</head><body{attrs}>{soup}</body></html>")
    return document, blocked


# ---------------------------------------------------------------- API

@bp.before_request
def _require_admin():
    """개인 메일이라 모든 라우트가 관리자 전용입니다 — 비로그인은 401, 로그인한 비관리자는 403."""
    if not _auth["is_authenticated"]():
        return jsonify({"error": "로그인이 필요합니다.", "code": "login_required"}), 401
    if not _auth["is_admin"]():
        return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403
    return None


@bp.after_request
def _no_store(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _where(args):
    clauses, params = [], []
    for word in unicodedata.normalize("NFC", args.get("q", "")).split()[:10]:
        clauses.append("search LIKE ? ESCAPE '\\'")
        params.append("%" + re.sub(r"([\\%_])", r"\\\1", word) + "%")
    if "folder" in args:
        clauses.append("folder = ?")
        params.append(args["folder"])
    if re.fullmatch(r"\d{4}", args.get("year", "")):
        clauses.append("date LIKE ?")
        params.append(args["year"] + "-%")
    if "date" in args:
        clauses.append("substr(date, 1, 10) = ?")   # 이상한 값이면 전체 대신 0통이 나옵니다
        params.append(args["date"])
    if args.get("attach") == "1":
        clauses.append("attachments > 0")
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


@bp.route("/api/mails")
def api_mails():
    start_sync()
    where, params = _where(request.args)
    page = max(1, request.args.get("page", 1, type=int))
    with closing(_connect()) as conn:
        total = conn.execute(f"SELECT COUNT(DISTINCT hash) FROM mails{where}", params).fetchone()[0]
        rows = conn.execute(
            "SELECT id, folder, date, subject, from_name, from_addr, to_text, snippet, attachments FROM mails "
            f"WHERE id IN (SELECT MIN(id) FROM mails{where} GROUP BY hash) "
            "ORDER BY date DESC, id LIMIT ? OFFSET ?", [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        folders = conn.execute("SELECT folder AS name, COUNT(DISTINCT hash) AS count FROM mails GROUP BY folder ORDER BY folder").fetchall()
        years = conn.execute("SELECT substr(date, 1, 4) AS year, COUNT(DISTINCT hash) AS count FROM mails GROUP BY 1 ORDER BY 1 DESC").fetchall()
    return jsonify({
        "success": True, "mails": [dict(r) for r in rows], "total": total, "page": page,
        "pages": max(1, -(-total // PAGE_SIZE)), "folders": [dict(r) for r in folders], "years": [dict(r) for r in years],
        "available": mails_root().is_dir(),
        "index": {k: _state[k] for k in ("running", "done", "total", "error")},
    })


def _load(mail_id):
    """(색인 행, 메일) 또는 (None, 오류 응답). 경로는 색인에서만 가져와 주소로 다른 파일을 열 수 없습니다."""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM mails WHERE id = ?", (mail_id,)).fetchone()
    if row is None:
        return None, (jsonify({"error": "메일을 찾을 수 없습니다"}), 404)
    try:
        with open(os.path.join(os.fsencode(mails_root()), bytes(row["path"])), "rb") as f:
            return row, email.message_from_binary_file(f, policy=_POLICY)
    except OSError:
        return None, (jsonify({"error": "메일 파일을 열 수 없습니다. Data 디스크 연결을 확인해 주세요."}), 404)


@bp.route("/api/mails/<mail_id>")
def api_mail(mail_id):
    row, message = _load(mail_id)
    if row is None:
        return message
    blocks, parts = split_message(message)
    inline = {}
    for i, part in enumerate(parts):
        url = f"/api/mails/{mail_id}/part/{i}?inline=1"
        for key in (_content_id(part), str(part.get("content-location") or "").strip()):
            if key:
                inline.setdefault(key, url)
    markup = "".join(text for kind, text in blocks if kind == "html")
    result = {"html": None, "text": None, "remote_blocked": False}
    if markup:
        joined = "<hr>".join(text if kind == "html" else f'<div style="white-space:pre-wrap">{html.escape(text)}</div>'
                             for kind, text in blocks)
        result["html"], result["remote_blocked"] = clean_html(joined, inline, request.args.get("images") == "1")
    else:
        result["text"] = "\n\n".join(text for _, text in blocks)
    attachments = []
    for i, part in enumerate(parts):
        url = f"/api/mails/{mail_id}/part/{i}"
        if result["html"] and f"{url}?inline=1" in result["html"]:
            continue   # 본문에 이미 보이는 그림
        attachments.append({"name": _attachment_name(part, i), "size": len(_part_bytes(part)), "url": url})
    return jsonify({
        "success": True, "id": mail_id, "subject": row["subject"], "date": row["date"], "folder": row["folder"],
        "from": decode_addresses(message.get("from")), "to": decode_addresses(message.get("to")),
        "cc": decode_addresses(message.get("cc")), "attachments": attachments, **result})


def _mail_file_path(root: Path, rel: bytes):
    """색인의 상대 경로가 메일 폴더 안을 가리키는지 확인한 전체 경로. 아니면 None."""
    if not rel or rel.startswith(b"/") or b"\x00" in rel:
        return None
    base = os.path.realpath(os.fsencode(root))
    try:
        joined = os.path.normpath(os.path.join(base, rel))
        if joined == base or os.path.commonpath([base, joined]) != base:
            return None
        if os.path.commonpath([base, os.path.realpath(joined)]) != base:
            return None
    except ValueError:   # 다른 드라이브 등
        return None
    return joined


@bp.route("/api/mails/<mail_id>", methods=["DELETE"])
def api_delete_mail(mail_id):
    """관리자 메일 삭제 — 같은 내용의 사본 .eml 까지 지우고, 그 내용 해시를 지운 메일로 남깁니다."""
    with _index_lock:
        with closing(_connect()) as conn:
            row = conn.execute("SELECT hash, subject FROM mails WHERE id = ?", (mail_id,)).fetchone()
            if row is None:
                return jsonify({"error": "메일을 찾을 수 없습니다"}), 404
            target_hash = row["hash"]
            entries = conn.execute("SELECT path FROM mails WHERE hash = ?", (target_hash,)).fetchall()
            root = mails_root()
            targets = []
            for entry in entries:
                path = _mail_file_path(root, bytes(entry["path"]))
                if path is None:
                    return jsonify({"error": "메일 파일 경로가 올바르지 않아 지우지 못했습니다."}), 500
                targets.append(path)
            removed = 0
            for path in targets:
                try:
                    info = os.lstat(path)
                except FileNotFoundError:
                    continue   # 파일이 이미 없으면 색인만 정리합니다
                if not stat.S_ISREG(info.st_mode):
                    return jsonify({"error": "메일 파일이 보통 파일이 아니라 지우지 못했습니다."}), 500
                try:
                    os.unlink(path)
                except OSError:
                    return jsonify({"error": "메일 파일을 지우지 못했습니다. Data 디스크 연결과 권한을 확인해 주세요."}), 500
                removed += 1
            with conn:
                conn.execute("INSERT OR REPLACE INTO deleted_mails (hash, deleted_at, subject) VALUES (?,?,?)",
                             (target_hash, datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"), row["subject"]))
                conn.execute("DELETE FROM mails WHERE hash = ?", (target_hash,))
    return jsonify({"success": True, "id": mail_id, "deleted": removed})


# 브라우저가 그림으로만 다루는 형식. SVG·HTML 은 스크립트가 들어갈 수 있어 항상 내려받게 합니다.
_IMAGE_SIGNATURES = ((b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"), (b"\x89PNG\r\n", "image/png"), (b"BM", "image/bmp"))


@bp.route("/api/mails/<mail_id>/part/<int:index>")
def api_mail_part(mail_id, index):
    row, message = _load(mail_id)
    if row is None:
        return message
    parts = split_message(message)[1]
    if index >= len(parts):
        return jsonify({"error": "첨부 파일을 찾을 수 없습니다"}), 404
    data = _part_bytes(parts[index])
    if request.args.get("inline") == "1":
        # 옛 메일은 그림을 octet-stream 으로 적기도 해, 적힌 형식 대신 내용의 앞부분을 봅니다
        mime = next((m for sig, m in _IMAGE_SIGNATURES if data.startswith(sig)), None)
        if mime:
            return Response(data, mimetype=mime)
    name = re.sub(r"[\x00-\x1f\x7f]", "", _attachment_name(parts[index], index))
    response = Response(data, mimetype="application/octet-stream")
    response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(name.encode('utf-8', 'replace'), safe='')}"
    return response
