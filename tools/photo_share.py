#!/usr/bin/env python3
"""사진 인덱스의 사진·동영상을 텔레그램 봇(TELEGRAM_BOT_TOKEN)으로 보냅니다.

텔레그램 봇은 먼저 말을 건 사람(또는 봇이 들어가 있는 그룹)에게만 보낼 수 있습니다.
  1) 받을 사람이 봇에게 /start 를 한 번 보냅니다. 봇은 등록 안 된 사람의 메시지를 무시하지만
     채팅 ID 를 챗봇 로그(telegram_bot.jsonl)에 남깁니다.
  2) 대시보드 사진 탭 → 📤 보내기 → 받는 사람 관리에서 그 ID 를 이름과 함께 등록합니다.
     (또는 `photo_share.py add <chat_id> <이름>`)
받는 사람 목록·보낸 기록은 사진 DB(photo_share_recipients, photo_share_log)에 둡니다 — git 에 올라가지 않습니다.
봇 주인(.env 의 TELEGRAM_CHAT_ID)은 등록하지 않아도 '나'로 보입니다.

사용법:
  photo_share.py list                       받는 사람 · 등록 후보(최근 /start 보낸 사람)
  photo_share.py add <chat_id> <이름>       받는 사람 등록 (그룹은 음수 ID)
  photo_share.py remove <chat_id>
  photo_share.py send <chat_id|이름> <사진ID>... [--caption 글] [--file]
민감 사진으로 지정된 사진은 보내지 않습니다.
"""
import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import photo_index as pix  # noqa: E402
import photo_ai  # noqa: E402

API = "https://api.telegram.org/bot{token}/{method}"
PHOTO_MAX_SIDE = 2560          # 텔레그램 사진은 어차피 이 정도로 줄어듭니다 (가로+세로 10000px 제한)
BOT_UPLOAD_LIMIT = 50 * 1024 * 1024   # 봇이 올릴 수 있는 파일 크기 한도
MAX_PER_SEND = 50              # 한 번에 보낼 수 있는 사진 수 (앨범 10장씩 나눠 보냄)
ALBUM = 10
VIDEO_AS_VIDEO = {".mp4", ".m4v", ".mov"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS photo_share_recipients (chat_id INTEGER PRIMARY KEY, name TEXT NOT NULL, added_at TEXT);
CREATE TABLE IF NOT EXISTS photo_share_log (id INTEGER PRIMARY KEY AUTOINCREMENT, sent_at TEXT, chat_id INTEGER,
    sha256 TEXT, as_file INTEGER, ok INTEGER, error TEXT);
CREATE INDEX IF NOT EXISTS idx_photo_share_log_sent ON photo_share_log(sent_at);
"""


class ShareError(Exception):
    pass


def ensure_tables(conn):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not {"photo_share_recipients", "photo_share_log"} <= tables:
        pix.with_db_retry(conn, lambda: conn.executescript(SCHEMA))


def _env():
    try:
        from shared_credentials import load_shared_environment
        load_shared_environment()
    except Exception:
        pass
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    return token, int(owner) if owner.lstrip("-").isdigit() else None


def _call(token, method, data=None, files=None, timeout=300):
    """텔레그램 Bot API 호출. 429(너무 자주)는 알려준 시간만큼 기다렸다 한 번 더 시도합니다."""
    import requests
    if not token:
        raise ShareError(".env 에 TELEGRAM_BOT_TOKEN 이 없습니다")
    for attempt in range(2):
        if files:
            for f in files.values():   # 다시 시도할 때 파일을 처음부터 읽도록
                if hasattr(f[1], "seek"):
                    f[1].seek(0)
        try:
            resp = requests.post(API.format(token=token, method=method), data=data, files=files, timeout=timeout)
        except requests.RequestException as exc:
            raise ShareError(f"텔레그램에 연결하지 못했습니다: {type(exc).__name__}") from None
        try:
            body = resp.json()
        except ValueError:
            raise ShareError(f"텔레그램 응답 오류 {resp.status_code}") from None
        if body.get("ok"):
            return body["result"]
        wait = (body.get("parameters") or {}).get("retry_after")
        if resp.status_code == 429 and wait and attempt == 0:
            time.sleep(min(int(wait), 60) + 1)
            continue
        desc = body.get("description", "")
        if "chat not found" in desc or "bot was blocked" in desc or "user is deactivated" in desc:
            desc += " — 받는 사람이 봇에게 /start 를 보냈는지, 봇을 차단하지 않았는지 확인하세요"
        raise ShareError(f"텔레그램 오류 {resp.status_code}: {desc}")
    raise ShareError("텔레그램 요청이 너무 잦습니다. 잠시 뒤 다시 시도하세요")


# ---------------------------------------------------------------- 받는 사람

def recipients(conn):
    """보낼 수 있는 곳 목록: 봇 주인('나') + 등록한 사람·그룹."""
    ensure_tables(conn)
    _, owner = _env()
    out = [{"chat_id": owner, "name": "나", "owner": True}] if owner else []
    out += [{"chat_id": r["chat_id"], "name": r["name"], "owner": False}
            for r in conn.execute("SELECT chat_id, name FROM photo_share_recipients ORDER BY name")
            if r["chat_id"] != owner]
    return out


def add_recipient(conn, chat_id, name):
    # (호출 쪽에서 pix.with_db_retry 로 감싸 잠김을 다시 시도합니다)
    ensure_tables(conn)
    name = (name or "").strip()[:40]
    if not name:
        raise ShareError("이름을 입력하세요")
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        raise ShareError("채팅 ID 는 숫자여야 합니다") from None
    conn.execute("INSERT INTO photo_share_recipients (chat_id, name, added_at) VALUES (?, ?, ?) "
                 "ON CONFLICT(chat_id) DO UPDATE SET name = excluded.name",
                 (chat_id, name, datetime.now().isoformat(timespec="seconds")))
    conn.commit()


def remove_recipient(conn, chat_id):
    ensure_tables(conn)
    conn.execute("DELETE FROM photo_share_recipients WHERE chat_id = ?", (int(chat_id),))
    conn.commit()


def _chatbot_log():
    custom = os.environ.get("CHATBOT_LOG_DIR", "").strip()
    base = Path(custom) if custom else Path(tempfile.gettempdir()) / "myAgent" / "chatbot_logs"
    return base / "telegram_bot.jsonl"


def candidates(conn, limit=20):
    """최근 봇에게 말을 걸었지만 아직 등록되지 않은 채팅 (챗봇 로그의 unauthorized_access).
    이름은 텔레그램 getChat 으로 알아냅니다 (봇과 대화한 적 있는 채팅만 됨)."""
    ensure_tables(conn)
    token, owner = _env()
    known = {r["chat_id"] for r in conn.execute("SELECT chat_id FROM photo_share_recipients")} | {owner}
    seen = {}
    log = _chatbot_log()
    if log.is_file():
        with open(log, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("event") == "unauthorized_access" and isinstance(e.get("chat_id"), int) \
                        and e["chat_id"] not in known:
                    seen[e["chat_id"]] = {"chat_id": e["chat_id"], "last_seen": e.get("ts"),
                                          "text": (e.get("user_text") or "")[:40]}
    out = sorted(seen.values(), key=lambda c: c["last_seen"] or "", reverse=True)[:limit]
    for c in out:
        try:
            chat = _call(token, "getChat", {"chat_id": c["chat_id"]}, timeout=10)
            c["name"] = chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
            c["username"] = chat.get("username")
            c["type"] = chat.get("type")
        except ShareError:
            c["name"] = None
    return out


# ---------------------------------------------------------------- 보내기

def _prepare(conn, roots, photo_id, as_file):
    """보낼 항목 하나: {kind, name, data|path, sha256}. 보낼 수 없으면 ShareError."""
    row = conn.execute(
        f"""SELECT p.id, p.sha256, COALESCE(p.media_type, 'image') AS media_type, {photo_ai._ROTATION_SQL} AS rotation,
                   EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 AND fl.sensitive = 1) AS sensitive
            FROM photos p WHERE p.id = ?""", (photo_id,)).fetchone()
    if row is None:
        raise ShareError(f"사진 {photo_id} 이 없습니다")
    if row["sensitive"]:
        raise ShareError("민감 사진은 보낼 수 없습니다")
    src = pix._find_source(conn, roots, photo_id)
    if src is None:
        raise ShareError("원본이 있는 매체가 연결되어 있지 않습니다")
    item = {"id": photo_id, "sha256": row["sha256"]}
    if row["media_type"] == "video" and not as_file:
        compat = pix.compat_path(row["sha256"])   # 브라우저용으로 변환해 둔 H.264 가 있으면 그것을 (어디서나 재생됨)
        path = compat if compat.is_file() else Path(src)
        item.update(kind="video" if path.suffix.lower() in VIDEO_AS_VIDEO else "document", path=path, name=Path(src).stem + path.suffix)
    elif as_file:
        item.update(kind="document", path=Path(src), name=Path(src).name)
    else:
        item.update(kind="photo", data=photo_ai.prepare_image(src, PHOTO_MAX_SIDE, row["rotation"]),
                    name=Path(src).stem + ".jpg")
    if "path" in item and item["path"].stat().st_size > BOT_UPLOAD_LIMIT:
        mb = item["path"].stat().st_size / 1e6
        raise ShareError(f"파일이 {mb:.0f}MB 라 봇으로 보낼 수 없습니다 (50MB 까지)")
    return item


def _file_id(msg):
    if msg.get("photo"):
        return msg["photo"][-1]["file_id"]
    for k in ("video", "document", "animation"):
        if msg.get(k):
            return msg[k]["file_id"]
    return None


def _send_chunk(token, chat_id, chunk, caption):
    """10개 이하 묶음을 한 채팅에 보냅니다. 처음 올린 파일은 file_id 를 기억해 두 번째 사람부터는 다시 올리지 않습니다."""
    files, media, handles = {}, [], []
    try:
        for i, it in enumerate(chunk):
            if it.get("file_id"):
                ref = it["file_id"]
            else:
                key = f"f{i}"
                fh = it["data"] if "data" in it else open(it["path"], "rb")
                if "path" in it:
                    handles.append(fh)
                files[key] = (it["name"], fh)
                ref = f"attach://{key}"
            m = {"type": it["kind"], "media": ref}
            if i == 0 and caption:
                m["caption"] = caption[:1024]
            if it["kind"] == "video":
                m["supports_streaming"] = True
            media.append(m)
        if len(chunk) == 1:   # 앨범은 2장 이상만 됩니다
            m = media[0]
            data = {"chat_id": chat_id, m["type"]: m["media"]}
            if m.get("caption"):
                data["caption"] = m["caption"]
            if m["media"].startswith("attach://"):
                data.pop(m["type"])
                files = {m["type"]: files[m["media"][9:]]}
            msgs = [_call(token, "send" + m["type"].capitalize(), data, files or None)]
        else:
            msgs = _call(token, "sendMediaGroup", {"chat_id": chat_id, "media": json.dumps(media)}, files or None)
    finally:
        for fh in handles:
            fh.close()
    for it, msg in zip(chunk, msgs):
        it["file_id"] = it.get("file_id") or _file_id(msg)


def send(conn, photo_ids, chat_ids, caption="", as_file=False):
    """사진들을 받는 사람마다 보냅니다. 결과: {"sent": [...], "skipped": [{id, error}], "failed": [{chat_id, error}]}."""
    ensure_tables(conn)
    token, _ = _env()
    if not token:
        raise ShareError(".env 에 TELEGRAM_BOT_TOKEN 이 없습니다")
    photo_ids = list(dict.fromkeys(int(i) for i in photo_ids))
    if not photo_ids:
        raise ShareError("보낼 사진을 고르세요")
    if len(photo_ids) > MAX_PER_SEND:
        raise ShareError(f"한 번에 {MAX_PER_SEND}장까지 보낼 수 있습니다")
    allowed = {r["chat_id"]: r["name"] for r in recipients(conn)}
    chat_ids = [int(c) for c in chat_ids]
    unknown = [c for c in chat_ids if c not in allowed]
    if unknown or not chat_ids:
        raise ShareError("받는 사람을 목록에서 고르세요" if not chat_ids else f"등록되지 않은 받는 사람: {unknown}")

    roots = pix._connected_roots(pix.load_config())
    items, skipped = [], []
    for pid in photo_ids:
        try:
            items.append(_prepare(conn, roots, pid, as_file))
        except ShareError as exc:
            skipped.append({"id": pid, "error": str(exc)})
        except Exception as exc:   # 이미지 해석 실패 등
            skipped.append({"id": pid, "error": f"파일을 읽지 못했습니다: {type(exc).__name__}"})
    if not items:
        raise ShareError("보낼 수 있는 사진이 없습니다: " + "; ".join(s["error"] for s in skipped[:3]))

    # 앨범에는 문서와 사진·동영상을 섞을 수 없어 종류별로 나눕니다
    groups = [[it for it in items if it["kind"] != "document"], [it for it in items if it["kind"] == "document"]]
    chunks = [g[i:i + ALBUM] for g in groups if g for i in range(0, len(g), ALBUM)]
    now = datetime.now().isoformat(timespec="seconds")
    sent, failed = [], []
    for chat_id in chat_ids:
        try:
            for n, chunk in enumerate(chunks):
                _send_chunk(token, chat_id, chunk, caption if n == 0 else "")
            sent.append({"chat_id": chat_id, "name": allowed[chat_id], "count": len(items)})
            ok, err = 1, None
        except ShareError as exc:
            failed.append({"chat_id": chat_id, "name": allowed[chat_id], "error": str(exc)})
            ok, err = 0, str(exc)
        def write_log():
            conn.executemany("INSERT INTO photo_share_log (sent_at, chat_id, sha256, as_file, ok, error) VALUES (?, ?, ?, ?, ?, ?)",
                             [(now, chat_id, it["sha256"], int(as_file), ok, err) for it in items])
            conn.commit()

        pix.with_db_retry(conn, write_log, immediate=True)
    return {"sent": sent, "skipped": skipped, "failed": failed}


# ---------------------------------------------------------------- 동영상 파일 보내기

def send_video_file(conn, path, chat_ids, caption="", name=None):
    """대시보드가 만든 동영상 파일 하나(예: 'N년 전 오늘' 추억 영상)를 받는 사람마다 보냅니다.
    돌려줌: send() 와 같은 모양 {"sent": [...], "skipped": [], "failed": [...]}."""
    ensure_tables(conn)
    token, _ = _env()
    if not token:
        raise ShareError(".env 에 TELEGRAM_BOT_TOKEN 이 없습니다")
    path = Path(path)
    if not path.is_file():
        raise ShareError("보낼 영상 파일이 없습니다")
    allowed = {r["chat_id"]: r["name"] for r in recipients(conn)}
    chat_ids = [int(c) for c in chat_ids]
    unknown = [c for c in chat_ids if c not in allowed]
    if unknown or not chat_ids:
        raise ShareError("받는 사람을 목록에서 고르세요" if not chat_ids else f"등록되지 않은 받는 사람: {unknown}")
    size = path.stat().st_size
    if size > BOT_UPLOAD_LIMIT:
        raise ShareError(f"파일이 {size / 1e6:.0f}MB 라 봇으로 보낼 수 없습니다 ({BOT_UPLOAD_LIMIT // (1024 * 1024)}MB 까지)")
    item = {"kind": "video" if path.suffix.lower() in VIDEO_AS_VIDEO else "document",
            "path": path, "name": name or path.name}
    sent, failed = [], []
    for chat_id in chat_ids:
        try:
            _send_chunk(token, chat_id, [item], caption)
            sent.append({"chat_id": chat_id, "name": allowed[chat_id], "count": 1})
        except ShareError as exc:
            failed.append({"chat_id": chat_id, "name": allowed[chat_id], "error": str(exc)})
    return {"sent": sent, "skipped": [], "failed": failed}


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="사진을 텔레그램 봇으로 보내기")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    a = sub.add_parser("add")
    a.add_argument("chat_id")
    a.add_argument("name")
    r = sub.add_parser("remove")
    r.add_argument("chat_id")
    s = sub.add_parser("send")
    s.add_argument("to", help="채팅 ID 또는 등록한 이름 (봇 주인은 '나')")
    s.add_argument("ids", nargs="+", type=int)
    s.add_argument("--caption", default="")
    s.add_argument("--file", action="store_true", help="원본 파일 그대로 (화질 유지, 50MB 까지)")
    args = ap.parse_args()

    conn = pix.connect(pix.load_config()["db_path"])
    try:
        if args.cmd == "list":
            for rc in recipients(conn):
                print(f"{rc['chat_id']:>14}  {rc['name']}")
            cands = candidates(conn)
            if cands:
                print("\n등록 후보 (최근 봇에게 말을 건 채팅):")
                for c in cands:
                    print(f"{c['chat_id']:>14}  {c.get('name') or '?'}  @{c.get('username') or '-'}  {c['last_seen']}  {c['text']!r}")
        elif args.cmd == "add":
            add_recipient(conn, args.chat_id, args.name)
            print("[+] 등록했습니다")
        elif args.cmd == "remove":
            remove_recipient(conn, args.chat_id)
            print("[+] 지웠습니다")
        elif args.cmd == "send":
            to = args.to
            if not to.lstrip("-").isdigit():
                match = [rc["chat_id"] for rc in recipients(conn) if rc["name"] == to]
                if not match:
                    raise ShareError(f"'{to}' 이라는 받는 사람이 없습니다 (`photo_share.py list`)")
                to = match[0]
            print(json.dumps(send(conn, args.ids, [to], args.caption, args.file), ensure_ascii=False, indent=1))
    except ShareError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
