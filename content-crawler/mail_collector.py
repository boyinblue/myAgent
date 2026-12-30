# -*- coding: utf-8 -*-
# 파일 인코딩: UTF-8
"""콘텐츠 크롤러 — 3사 이메일(IMAP) .eml 증분 수집

콘텐츠 크롤러(Crawler)의 일과 중 하나로, Gmail·Daum·Naver 받은메일함(INBOX)을
IMAP(SSL 993)으로 읽어 Mails 폴더에 .eml 파일로 저장합니다.

- 자격증명: 루트 .env 의 <PROVIDER>_EMAIL / <PROVIDER>_APP_PASSWORD
  (Gmail: GOOGLE_EMAIL·GOOGLE_APP_PASSWORD, Daum: DAUM_EMAIL·DAUM_APP_PASSWORD,
   Naver: NAVER_EMAIL·NAVER_APP_PASSWORD). 값은 로그에 남기지 않습니다.
- 저장 위치: <Mails 루트>/{Gmail,Daum,Naver}/  — Mails 루트는 config.json 의
  mail_sync.root, 없으면 photo_index.media[0].path/Mails (대시보드 메일 탭과 같은 폴더).
- 파일 이름: YYYYMMDD_HHMM_<보낸이 주소>_<제목>.eml — 기존 내보내기 메일과 같은 규칙.
- 증분 동기화: .runtime/mail_sync_state.json 에 메일함별 UIDVALIDITY·UIDNEXT·마지막 UID 와
  이미 저장한 메일의 Message-ID 목록을 두어, 다시 실행해도 같은 메일을 두 번 저장하지 않습니다.
- 메일은 BODY.PEEK[] 로 읽어 서버에 읽음 표시를 남기지 않고, 받은편지함은 readonly 로 엽니다.

단독 실행:
    python content-crawler/mail_collector.py
그 밖에는 content-crawler/main.py 가 크롤링 마지막 단계에서 호출합니다(--only mail 로 이것만 실행).
"""

import email
import email.policy
import hashlib
import imaplib
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = PROJECT_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
import disk_detach  # noqa: E402  💾 디스크 안전 분리 — drain 중에는 새 메일 수집을 시작하지 않음

STATE_PATH = PROJECT_ROOT / ".runtime" / "mail_sync_state.json"
STATUS_PATH = PROJECT_ROOT / ".runtime" / "mail_sync_status.json"
STATE_VERSION = 1
KST = timezone(timedelta(hours=9))
FILENAME_MAX_BYTES = 150          # 파일 이름 한도(바이트) — 기존 내보내기 메일과 비슷하게
CHECKPOINT_EVERY = 50             # 이만큼 저장할 때마다 상태를 적어 둬 중간에 끊겨도 이어 갑니다
FETCH_TIMEOUT = 60                # IMAP 소켓 타임아웃(초)
DEFAULT_MAILBOXES = ("INBOX",)

ACCOUNTS = (
    {"key": "Gmail", "host": "imap.gmail.com", "port": 993,
     "email_env": "GOOGLE_EMAIL", "password_env": "GOOGLE_APP_PASSWORD"},
    {"key": "Daum", "host": "imap.daum.net", "port": 993,
     "email_env": "DAUM_EMAIL", "password_env": "DAUM_APP_PASSWORD"},
    {"key": "Naver", "host": "imap.naver.com", "port": 993,
     "email_env": "NAVER_EMAIL", "password_env": "NAVER_APP_PASSWORD"},
)

_FORBIDDEN_CHARS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


class MailSyncError(Exception):
    """메일 수집 중 멈춰야 할 오류 (비밀번호 등 자격증명은 메시지에 넣지 않습니다)."""


# ---------------------------------------------------------------- 설정·상태 파일

def mail_root(config=None) -> Path:
    """Mails 루트 폴더. config.json 의 mail_sync.root → photo_index.media[0].path/Mails."""
    cfg = (config or {}).get("mail_sync") or {}
    if cfg.get("root"):
        return Path(cfg["root"])
    media = ((config or {}).get("photo_index") or {}).get("media") or []
    if media and media[0].get("path"):
        return Path(media[0]["path"]) / "Mails"
    return Path("/mnt/data1/Mails")


def load_state(path=None) -> dict:
    """증분 동기화 상태를 읽습니다. 파일이 없거나 깨졌으면 새로 시작합니다."""
    data = _read_json(path or STATE_PATH)
    if not isinstance(data.get("mailboxes"), dict):
        data["mailboxes"] = {}
    if not isinstance(data.get("message_ids"), dict):
        data["message_ids"] = {}
    data.setdefault("version", STATE_VERSION)
    return data


def save_state(state: dict, path=None) -> None:
    _write_json(path or STATE_PATH, state)


def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 파일 이름

def _clean_part(text, fallback):
    """파일 이름에 쓸 수 없는 글자와 앞뒤 점·공백을 정리합니다."""
    text = unicodedata.normalize("NFC", str(text or ""))
    text = _FORBIDDEN_CHARS.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text or fallback


def _truncate_bytes(text, max_bytes):
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", "ignore").rstrip(" .")


def message_datetime(message, fallback=None):
    """메일의 Date 헤더를 KST 로. 헤더가 없거나 이상하면 fallback(기본: 지금)."""
    try:
        parsed = parsedate_to_datetime(str(message.get("Date") or "").strip())
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=KST)
        parsed = parsed.astimezone(KST)
        if 1980 <= parsed.year <= datetime.now(KST).year + 1:
            return parsed
    except (TypeError, ValueError, IndexError, OverflowError):
        pass
    return fallback or datetime.now(KST)


def sender_address(message):
    """<보낸이> — 보낸 사람 이메일 주소(없으면 이름)."""
    try:
        raw = str(message.get("From") or "")
        name, addr = parseaddr(raw)
    except Exception:
        raw, name, addr = "", "", ""
    value = (addr or name or raw or "").strip()
    value = _clean_part(value, "unknown").replace(" ", "_")
    return _truncate_bytes(value, 64) or "unknown"


def subject_text(message):
    try:
        value = message.get("Subject")
    except Exception:
        value = ""
    text = str(value or "").strip()
    return text or "[제목없음]"


def build_filename(message, when=None) -> str:
    """YYYYMMDD_HHMM_<보낸이>_<제목>.eml — 150바이트 안쪽으로 제목을 줄입니다."""
    when = when or message_datetime(message)
    stamp = when.strftime("%Y%m%d_%H%M")
    sender = sender_address(message)
    subject = _clean_part(subject_text(message), "[제목없음]")
    prefix = f"{stamp}_{sender}_"
    budget = FILENAME_MAX_BYTES - len(".eml".encode("utf-8")) - len(prefix.encode("utf-8"))
    subject = _truncate_bytes(subject, max(budget, 24))
    return f"{prefix}{subject}.eml"


# ---------------------------------------------------------------- 메일 한 통

def parse_message(raw: bytes) -> dict:
    """원문 바이트 → {key, filename} (헤더는 사람이 읽는 글자로 풀어서)."""
    try:
        message = email.message_from_bytes(raw, policy=email.policy.default)
    except Exception:
        message = email.message_from_bytes(raw)
    try:
        msgid = str(message.get("Message-ID") or "").strip().lower()
    except Exception:
        msgid = ""
    key = msgid or f"sha256:{hashlib.sha256(raw).hexdigest()}"
    try:
        filename = build_filename(message)
    except Exception:
        filename = f"{datetime.now(KST):%Y%m%d_%H%M}_unknown_메일.eml"
    return {"key": key, "filename": filename}


def _existing_matches(path: Path, raw: bytes) -> bool:
    try:
        return path.stat().st_size == len(raw) and path.read_bytes() == raw
    except OSError:
        return False


def reserve_path(folder: Path, filename: str, raw: bytes):
    """저장할 경로. 같은 이름이 없으면 그 이름, 같은 내용이 이미 있으면 None, 다르면 _2·_3…"""
    stem, suffix = filename[:-4], filename[-4:]
    for n in range(1, 100):
        name = filename if n == 1 else f"{stem}_{n}{suffix}"
        path = folder / name
        if not path.exists():
            return path
        if _existing_matches(path, raw):
            return None
    raise MailSyncError("같은 이름의 메일 파일이 너무 많습니다")


def save_message(path: Path, raw: bytes) -> None:
    """임시 파일에 다 쓴 뒤 바꿔치기 — 받는 중에 반쪽 .eml 이 보이지 않게."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.part")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- IMAP

def _connect_imap(host, port, email_addr, password):
    conn = imaplib.IMAP4_SSL(host, port, timeout=FETCH_TIMEOUT)
    try:
        conn.login(email_addr, password)
    except Exception:
        try:
            conn.logout()
        except Exception:
            pass
        raise
    return conn


def _uid_number(conn, name):
    try:
        data = conn.response(name)[1]
        return int(data[0]) if data and data[0] is not None else None
    except (TypeError, ValueError, IndexError):
        return None


def search_uids(conn, last_uid=None):
    """last_uid 다음의 UID 목록. last_uid 가 None 이면 전체."""
    if last_uid is None:
        typ, data = conn.uid("SEARCH", None, "ALL")
        if typ != "OK":
            raise MailSyncError("UID SEARCH 실패")
        return sorted(int(x) for x in (data[0] or b"").split())
    typ, data = conn.uid("SEARCH", None, f"UID {last_uid + 1}:*")
    if typ != "OK":
        raise MailSyncError("UID SEARCH 실패")
    # `UID n:*` 는 n 보다 큰 UID 가 없을 때도 마지막 메일 하나를 돌려줄 수 있어 다시 거릅니다
    return sorted(u for u in (int(x) for x in (data[0] or b"").split()) if u > last_uid)


def fetch_message(conn, uid) -> bytes:
    typ, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if typ != "OK":
        raise MailSyncError(f"UID {uid} FETCH 실패")
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and item[1] is not None:
            return item[1]
    raise MailSyncError(f"UID {uid} 본문이 비어 있습니다")


def collect_mailbox(conn, state, state_key, folder, mailbox="INBOX", checkpoint=None) -> dict:
    """한 메일함을 증분 수집합니다. state 를 제자리에서 갱신합니다."""
    typ, _data = conn.select(mailbox, readonly=True)
    if typ != "OK":
        raise MailSyncError(f"{mailbox} 메일함을 열지 못했습니다")
    uidvalidity = _uid_number(conn, "UIDVALIDITY")
    uidnext = _uid_number(conn, "UIDNEXT")
    mailboxes = state.setdefault("mailboxes", {})
    seen = state.setdefault("message_ids", {})
    prev = mailboxes.get(state_key) or {}
    same_uidvalidity = uidvalidity is not None and prev.get("uidvalidity") == uidvalidity
    last_uid = prev.get("last_uid") if same_uidvalidity else None

    result = {"saved": 0, "duplicates": 0, "failed": 0, "checked": 0,
              "uidvalidity": uidvalidity, "uidnext": uidnext, "unchanged": False}
    if (same_uidvalidity and uidnext is not None and prev.get("uidnext") == uidnext
            and not prev.get("retry_uids")):
        result["unchanged"] = True
        result["last_uid"] = last_uid
        return result

    base_count = int(prev.get("count") or 0) if same_uidvalidity else 0
    # 지난번에 읽지 못한 UID 가 있으면 이번에 다시 시도합니다 (UIDVALIDITY 가 바뀌면 버림)
    retry_previous = list(prev.get("retry_uids") or []) if same_uidvalidity else []
    uids = sorted(set(search_uids(conn, last_uid)) | {int(u) for u in retry_previous})
    top_uid = last_uid or 0
    retry_uids = []
    folder = Path(folder)

    def state_now():
        return {"uidvalidity": uidvalidity, "uidnext": uidnext, "last_uid": top_uid,
                "count": base_count + result["saved"], "retry_uids": sorted(set(retry_uids))}

    for uid in uids:
        if disk_detach.active():   # 💾 디스크 분리 준비 중 — 남은 메일은 다음에 이어서
            print("[i] 디스크 분리 준비 중이라 메일 수집을 멈춥니다", flush=True)
            break
        result["checked"] += 1
        top_uid = max(top_uid, uid)
        try:
            raw = fetch_message(conn, uid)
        except (MailSyncError, imaplib.IMAP4.error, OSError) as exc:
            result["failed"] += 1
            retry_uids.append(uid)
            print(f"[!] {state_key} UID {uid} 읽기 실패: {type(exc).__name__}")
            continue
        if not raw:
            result["failed"] += 1
            retry_uids.append(uid)
            continue
        parsed = parse_message(raw)
        if parsed["key"] in seen:
            result["duplicates"] += 1
        else:
            path = reserve_path(folder, parsed["filename"], raw)
            if path is None:
                result["duplicates"] += 1
            else:
                save_message(path, raw)
                seen[parsed["key"]] = f"{state_key.rsplit(':', 1)[0]}/{path.name}"
                result["saved"] += 1
        result["last_uid"] = top_uid
        if checkpoint and result["saved"] and result["saved"] % CHECKPOINT_EVERY == 0:
            mailboxes[state_key] = state_now()
            checkpoint()

    mailboxes[state_key] = state_now()
    result["last_uid"] = top_uid
    return result


def collect_account(account, root, state, mailboxes=None, connect=None, checkpoint=None) -> dict:
    """한 서비스(Gmail/Daum/Naver)의 메일함들을 수집합니다. 오류는 결과에 담아 돌려줍니다."""
    key = account["key"]
    email_addr = (os.getenv(account["email_env"]) or "").strip()
    password = (os.getenv(account["password_env"]) or "").strip()
    if not email_addr or not password:
        print(f"[i] {key}: 자격증명 {account['email_env']}/{account['password_env']} 이(가) 없어 건너뜁니다")
        return {"saved": 0, "duplicates": 0, "failed": 0, "skipped": True, "error": "자격증명 없음"}
    connect = connect or _connect_imap
    conn = None
    totals = {"saved": 0, "duplicates": 0, "failed": 0, "error": ""}
    try:
        conn = connect(account["host"], account["port"], email_addr, password)
        folder = Path(root) / key
        for mailbox in (mailboxes or DEFAULT_MAILBOXES):
            state_key = f"{key}:{mailbox}"
            try:
                res = collect_mailbox(conn, state, state_key, folder, mailbox, checkpoint=checkpoint)
            except (MailSyncError, imaplib.IMAP4.error, OSError) as exc:
                totals["error"] = f"{mailbox}: {type(exc).__name__}"
                print(f"[!] {key} {mailbox} 수집 실패: {type(exc).__name__}: {exc}")
                continue
            totals["saved"] += res["saved"]
            totals["duplicates"] += res["duplicates"]
            totals["failed"] += res["failed"]
            if res.get("unchanged"):
                print(f"[i] {key} {mailbox}: 새 메일 없음")
            else:
                print(f"[+] {key} {mailbox}: 신규 {res['saved']:,}통 저장 · 중복 {res['duplicates']:,}통 건너뜀"
                      f" · 실패 {res['failed']:,}통 (확인 {res['checked']:,}통)")
    except Exception as exc:   # 로그인 실패 등 — 다른 서비스는 계속
        totals["error"] = type(exc).__name__
        print(f"[!] {key} 메일 수집 실패: {type(exc).__name__}: {exc}")
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass
    return totals


def collect_mail(config=None, accounts=None, mailboxes=None, connect=None) -> dict:
    """3사 메일 .eml 증분 수집 (크롤러 일과에서 호출). 결과 요약을 돌려줍니다."""
    cfg = (config or {}).get("mail_sync") or {}
    if cfg.get("enabled") is False:
        print("[i] mail_sync 가 config.json 에서 꺼져 있어 이메일 수집을 건너뜁니다")
        return {"saved": 0, "accounts": {}, "disabled": True}
    if disk_detach.active():   # 💾 디스크 분리 준비 중 — 새 수집을 시작하지 않습니다
        print("[i] 디스크 분리 준비 중이라 이메일 수집을 건너뜁니다")
        return {"saved": 0, "accounts": {}, "skipped": True}
    root = mail_root(config)
    state = load_state()
    mailbox_list = list(mailboxes or cfg.get("mailboxes") or DEFAULT_MAILBOXES)
    wanted = cfg.get("accounts")
    account_list = [a for a in (accounts or ACCOUNTS) if not wanted or a["key"] in wanted]
    started = datetime.now(KST).isoformat(timespec="seconds")
    print(f"\n[*] 이메일 수집(IMAP → .eml) 시작: {root}")
    results = {}
    for account in account_list:
        if disk_detach.active():
            print("[i] 디스크 분리 준비 중이라 메일 수집을 멈춥니다", flush=True)
            break
        results[account["key"]] = collect_account(
            account, root, state, mailboxes=mailbox_list, connect=connect,
            checkpoint=lambda: save_state(state))
        save_state(state)
    saved_total = sum(r.get("saved", 0) for r in results.values())
    state["updated_at"] = datetime.now(KST).isoformat(timespec="seconds")
    save_state(state)
    _write_json(STATUS_PATH, {
        "started_at": started, "finished_at": state["updated_at"], "saved": saved_total,
        "accounts": {k: {"saved": v.get("saved", 0), "duplicates": v.get("duplicates", 0),
                         "failed": v.get("failed", 0), "error": v.get("error", "")}
                     for k, v in results.items()},
    })
    detail = " / ".join(f"{k} {v.get('saved', 0):,}통" for k, v in results.items())
    print(f"[+] 이메일 수집 완료: 신규 {saved_total:,}통 저장 ({detail})")
    return {"saved": saved_total, "accounts": results}


def main():
    """단독 실행용: python content-crawler/mail_collector.py"""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from utils.secrets import load_environment
    load_environment()
    config = None
    config_path = PROJECT_ROOT / "config.json"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("[!] config.json 을 읽지 못해 기본 경로로 진행합니다")
    result = collect_mail(config)
    return 0 if result.get("saved", 0) >= 0 else 1


if __name__ == "__main__":
    sys.exit(main())
