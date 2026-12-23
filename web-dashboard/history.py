# -*- coding: utf-8 -*-
"""History 탭 API: 가족 인생 연표.

사람마다 선 하나, 등록한 시점마다 점 하나입니다. 시점에는 대표사진을 붙일 수 있습니다.
사진은 내용(sha256) 기준으로 기억하므로 파일을 옮기거나 다시 스캔해도 연결이 남습니다.
저장 위치는 사진 DB(photo_index.db)입니다.
"""

import re
import sqlite3
from datetime import date, datetime

from flask import Blueprint, jsonify, request

import photos

# 처음 한 번만 넣습니다. 이름과 생일은 화면의 '인물 설정'·'자동차 설정'에서 고칩니다
DEFAULT_PEOPLE = [
    ("가족 1", "#2563eb", "person"), ("가족 2", "#db2777", "person"),
    ("가족 3", "#16a34a", "person"), ("가족 4", "#ea580c", "person"),
    ("자동차", "#0891b2", "car"),
]
# 선의 종류: person 은 인물 설정, car 는 자동차 설정에서 고칩니다
KINDS = ("person", "car")
# 자동차 선은 이미 쓰던 DB에도 한 번만 들어갑니다 (history_meta 의 car_lane_seeded)
CAR_LANE = ("자동차", "#0891b2", "car")
# 새 항목에 색을 따로 정하지 않으면 이미 쓰는 색을 피해 차례로 고릅니다
PALETTE = ["#0891b2", "#7c3aed", "#be123c", "#0d9488", "#c2410c", "#4f46e5", "#a21caf", "#65a30d"]
TITLE_MAX, NOTE_MAX, NAME_MAX = 100, 2000, 20
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
HISTORY_TABLES = ("history_people", "history_events", "history_event_people", "history_meta")

SCHEMA = """
CREATE TABLE IF NOT EXISTS history_people (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, birth TEXT, end_date TEXT, color TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'person');
CREATE TABLE IF NOT EXISTS history_events (
    id INTEGER PRIMARY KEY, date TEXT NOT NULL, title TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    photo_sha256 TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS history_event_people (
    event_id INTEGER NOT NULL, person_id INTEGER NOT NULL, PRIMARY KEY (event_id, person_id));
CREATE TABLE IF NOT EXISTS history_meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

bp = Blueprint("history", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}
ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


class BadInput(ValueError):
    pass


def register_history_routes(app, is_authenticated, is_admin=None):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin or (lambda: False)
    app.register_blueprint(bp)


@bp.before_request
def _require_login():
    # 열람(GET /api/history)은 로그인한 사람 누구나, 시점·인물 등록/수정/삭제는 관리자만
    if not _auth["is_authenticated"]():
        return jsonify({"error": "Unauthorized"}), 403
    if request.method != "GET" and not _auth["is_admin"]():
        return _admin_required()


@bp.errorhandler(BadInput)
def _bad_input(exc):
    return jsonify({"error": str(exc)}), 400


@bp.errorhandler(sqlite3.OperationalError)
def _db_busy(exc):
    """DB 잠김 → 재시도 후에도 잠겨 있으면 JSON 503 db_busy 로 안내합니다."""
    if photos._is_db_locked(exc):
        return jsonify({"error": photos.DB_BUSY_MESSAGE, "code": "db_busy", "detail": str(exc)}), 503
    return jsonify({"error": f"DB를 쓸 수 없습니다. 잠시 뒤 다시 시도하세요. ({exc})",
                    "code": "db_error"}), 503


def _connect():
    conn, _ = photos._db()
    if conn is None:
        raise BadInput("사진 DB가 없습니다. 먼저 사진을 스캔하세요.")

    def prepare():
        have = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (%s)" % ", ".join("?" * len(HISTORY_TABLES)),
            HISTORY_TABLES)}
        if have != set(HISTORY_TABLES):
            conn.executescript(SCHEMA)
        _migrate_kind(conn)
        if not conn.execute("SELECT 1 FROM history_people").fetchone():
            conn.executemany("INSERT OR IGNORE INTO history_people (id, name, color, kind) VALUES (?, ?, ?, ?)",
                             [(i, name, color, kind) for i, (name, color, kind) in enumerate(DEFAULT_PEOPLE, 1)])
            conn.commit()
        _seed_car_lane(conn)

    photos.with_db_retry(conn, prepare)
    return conn


def _migrate_kind(conn):
    """예전 DB 에 없는 열(kind, end_date)을 더하고, 인물로 들어가 있던 '자동차' 선을 자동차로 옮깁니다.
    end_date 는 자동차의 말소일(아직 말소되지 않았으면 NULL)입니다.
    바꿀 것이 없으면 UPDATE 문을 실행하지 않아 읽기 요청이 쓰기 잠금을 잡지 않습니다."""
    columns = {r[1] for r in conn.execute("PRAGMA table_info(history_people)")}
    changed = False
    if "kind" not in columns:
        conn.execute("ALTER TABLE history_people ADD COLUMN kind TEXT NOT NULL DEFAULT 'person'")
        changed = True
    if "end_date" not in columns:
        conn.execute("ALTER TABLE history_people ADD COLUMN end_date TEXT")
        changed = True
    if conn.execute("SELECT 1 FROM history_people WHERE name = ? AND kind = 'person' LIMIT 1", (CAR_LANE[0],)).fetchone():
        cur = conn.execute("UPDATE history_people SET kind = 'car' WHERE name = ? AND kind = 'person'", (CAR_LANE[0],))
        if cur.rowcount:
            changed = True
    if changed:
        conn.commit()


def _seed_car_lane(conn):
    """자동차 선을 딱 한 번만 넣습니다. 나중에 이름을 바꾸거나 지워도 되살아나지 않습니다."""
    if conn.execute("SELECT 1 FROM history_meta WHERE key = 'car_lane_seeded'").fetchone():
        return
    if not conn.execute("SELECT 1 FROM history_people WHERE name = ?", (CAR_LANE[0],)).fetchone():
        conn.execute("INSERT INTO history_people (name, color, kind) VALUES (?, ?, ?)", CAR_LANE)
    conn.execute("INSERT OR IGNORE INTO history_meta (key, value) VALUES ('car_lane_seeded', '1')")
    conn.commit()


def parse_date(value):
    """'2015', '2015-3', '2015.03.01' → '2015', '2015-03', '2015-03-01'. 옛일은 연도나 달까지만 알아도 됩니다."""
    m = re.fullmatch(r"(\d{4})(?:[-./년\s]+(\d{1,2}))?(?:[-./월\s]+(\d{1,2}))?[년월일.\s]*", str(value or "").strip())
    if not m:
        raise BadInput("날짜는 2015, 2015-03, 2015-03-01 중 한 가지 형식으로 적어 주세요.")
    parts = [int(p) for p in m.groups() if p]
    try:
        day = date(*(parts + [1, 1])[:3])
    except ValueError:
        raise BadInput("없는 날짜입니다.")
    if day.year < 1900 or day > date.today():
        raise BadInput("1900년부터 오늘까지의 날짜만 넣을 수 있습니다.")
    return day.isoformat()[:(4, 7, 10)[len(parts) - 1]]


def _end_label(kind):
    """같은 종료일 열을 자동차는 말소일, 사람은 기일로 부릅니다."""
    return "말소일" if kind == "car" else "기일"


def parse_end_date(value, kind="car"):
    """자동차 말소일은 '2025-03-15' 처럼 연-월-일까지 적습니다. 빈 값이면 None(운행 중)."""
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, (bool, int, float, list, dict)):
        raise BadInput(f"{_end_label(kind)}은 2025-03-15처럼 연-월-일까지 적어 주세요.")
    try:
        day = parse_date(value)
    except BadInput:
        raise BadInput(f"{_end_label(kind)}은 없는 날짜이거나 2025-03-15처럼 연-월-일까지 적어 주세요.")
    if len(day) != 10:
        raise BadInput(f"{_end_label(kind)}은 2025-03-15처럼 연-월-일까지 적어 주세요.")
    return day


def _check_end_after_start(start, end, kind):
    if not start or not end:
        return
    y, m, d = (start.split("-") + ["01", "01"])[:3]
    if f"{y}-{m}-{d}" > end:
        raise BadInput(f"{_end_label(kind)}은 {'출고일' if kind == 'car' else '생일'}보다 앞설 수 없습니다.")


def _text(value, limit, label, required=False):
    text = str(value or "").strip()
    if required and not text:
        raise BadInput(f"{label} 칸을 채워 주세요.")
    if len(text) > limit:
        raise BadInput(f"{label} 칸에는 {limit}자까지 쓸 수 있습니다.")
    return text


def _color(value):
    color = str(value or "").strip().lower()
    if not COLOR_RE.fullmatch(color):
        raise BadInput("색은 #0891b2 처럼 #RRGGBB 형식으로 적어 주세요.")
    return color


def _kind(value, default):
    kind = str(value or "").strip().lower()
    if not kind:
        return default
    if kind not in KINDS:
        raise BadInput("종류는 person(인물) 또는 car(자동차)만 쓸 수 있습니다.")
    return kind


def _people(conn):
    return [dict(r) for r in conn.execute("SELECT id, name, birth, end_date, color, kind FROM history_people ORDER BY id")]


def _snapshot(conn):
    people_of = {}
    for r in conn.execute("SELECT event_id, person_id FROM history_event_people ORDER BY person_id"):
        people_of.setdefault(r["event_id"], []).append(r["person_id"])
    # 민감 사진으로 지정됐거나 파일이 사라진 사진은 보내지 않습니다 (시점은 그대로 보임)
    rows = conn.execute(
        f"""SELECT e.id, e.date, e.title, e.note, p.id AS photo_id, {photos.ROTATION_SQL} AS rotation
            FROM history_events e
            LEFT JOIN photos p ON p.sha256 = e.photo_sha256 AND NOT {photos.SENSITIVE_SQL}
                 AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)
            ORDER BY e.date, e.id""").fetchall()
    return {"people": _people(conn), "events": [{
        "id": r["id"], "date": r["date"], "title": r["title"], "note": r["note"], "people": people_of.get(r["id"], []),
        "photo": {"id": r["photo_id"], "rotation": r["rotation"] or 0} if r["photo_id"] else None,
    } for r in rows]}


@bp.route("/api/history")
def api_history():
    conn = _connect()
    try:
        return jsonify(_snapshot(conn))
    finally:
        conn.close()


@bp.route("/api/history/events", methods=["POST"])
@bp.route("/api/history/events/<int:event_id>", methods=["PUT", "DELETE"])
def api_history_event(event_id=None):
    """시점 등록·수정·삭제. body: {date, title, note, people: [id], photo_id}.
    photo_id 가 없으면 사진은 그대로 두고, null 이면 사진을 뺍니다."""
    conn = _connect()
    try:
        if event_id is not None and not conn.execute("SELECT 1 FROM history_events WHERE id = ?", (event_id,)).fetchone():
            return jsonify({"error": "이미 지워진 시점입니다."}), 404
        if request.method == "DELETE":
            def delete_event():
                conn.execute("DELETE FROM history_event_people WHERE event_id = ?", (event_id,))
                conn.execute("DELETE FROM history_events WHERE id = ?", (event_id,))
                conn.commit()

            photos.with_db_retry(conn, delete_event, immediate=True)
        else:
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                raise BadInput("잘못된 요청입니다.")
            fields = {
                "date": parse_date(body.get("date")),
                "title": _text(body.get("title"), TITLE_MAX, "제목", required=True),
                "note": _text(body.get("note"), NOTE_MAX, "설명"),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            picked = body.get("people") if isinstance(body.get("people"), list) else []
            people = [p["id"] for p in _people(conn) if p["id"] in picked]
            if not people:
                raise BadInput("누구의 시점인지 한 명 이상 골라 주세요.")
            if "photo_id" in body:
                photo = photos._get_visible_photo(conn, body["photo_id"]) if body["photo_id"] is not None else None
                if body["photo_id"] is not None and (photo is None or photo["sensitive"]):
                    raise BadInput("쓸 수 없는 사진입니다.")
                fields["photo_sha256"] = photo["sha256"] if photo else None
            def write_event():
                if event_id is None:
                    eid = conn.execute(
                        f"INSERT INTO history_events ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                        list(fields.values())).lastrowid
                else:
                    eid = event_id
                    conn.execute(f"UPDATE history_events SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                                 [*fields.values(), event_id])
                    conn.execute("DELETE FROM history_event_people WHERE event_id = ?", (event_id,))
                conn.executemany("INSERT INTO history_event_people (event_id, person_id) VALUES (?, ?)",
                                 [(eid, p) for p in people])
                conn.commit()
                return eid

            event_id = photos.with_db_retry(conn, write_event, immediate=True)
        return jsonify({"id": event_id, **_snapshot(conn)})
    finally:
        conn.close()


@bp.route("/api/history/people", methods=["POST"])
def api_history_person_new():
    """새 항목(사람·자동차) 추가. body: {name, birth?, color?, kind?} — kind 기본값은 person"""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise BadInput("잘못된 요청입니다.")
    name = _text(body.get("name"), NAME_MAX, "이름", required=True)
    birth = parse_date(body["birth"]) if body.get("birth") else None
    color = _color(body["color"]) if body.get("color") else None
    kind = _kind(body.get("kind"), "person")
    end_date = parse_end_date(body.get("end_date"), kind) if "end_date" in body else None
    _check_end_after_start(birth, end_date, kind)
    conn = _connect()
    try:
        if conn.execute("SELECT 1 FROM history_people WHERE name = ?", (name,)).fetchone():
            raise BadInput(f"'{name}' 항목이 이미 있습니다.")
        if not color:
            used = {r[0] for r in conn.execute("SELECT color FROM history_people")}
            color = next((c for c in PALETTE if c not in used), PALETTE[len(used) % len(PALETTE)])

        def add_person():
            pid = conn.execute("INSERT INTO history_people (name, birth, end_date, color, kind) VALUES (?, ?, ?, ?, ?)",
                               (name, birth, end_date, color, kind)).lastrowid
            conn.commit()
            return pid

        person_id = photos.with_db_retry(conn, add_person, immediate=True)
        return jsonify({"id": person_id, **_snapshot(conn)})
    finally:
        conn.close()


@bp.route("/api/history/people", methods=["PUT"])
def api_history_people():
    """이름·생일·색(·종류·말소일) 고치기. body: {people: [{id, name, birth, color?, kind?, end_date?}]}
    color·kind 를 보내지 않으면 지금 것을 그대로 두고, end_date 는 열을 보내면 null 로 비울 수 있습니다."""
    body = request.get_json(silent=True)
    items = body.get("people") if isinstance(body, dict) else None
    if not isinstance(items, list) or not all(isinstance(p, dict) for p in items):
        raise BadInput("잘못된 요청입니다.")
    conn = _connect()
    try:
        current = {r["id"]: dict(r) for r in conn.execute("SELECT id, birth, end_date, kind FROM history_people")}
        rows = []
        for p in items:
            pid = p.get("id")
            known = current.get(pid, {})
            name = _text(p.get("name"), NAME_MAX, "이름", required=True)
            birth = parse_date(p["birth"]) if p.get("birth") else None
            kind = _kind(p.get("kind"), known.get("kind"))
            has_end = "end_date" in p
            end_date = parse_end_date(p.get("end_date"), kind) if has_end else known.get("end_date")
            _check_end_after_start(birth, end_date, kind or "person")
            rows.append((name, birth, 1 if has_end else 0, end_date,
                         _color(p["color"]) if p.get("color") else None,
                         _kind(p.get("kind"), None), pid))

        def save_people():
            conn.executemany(
                "UPDATE history_people SET name = ?, birth = ?, "
                "end_date = CASE WHEN ? THEN ? ELSE end_date END, "
                "color = COALESCE(?, color), kind = COALESCE(?, kind) WHERE id = ?",
                rows)
            conn.commit()

        photos.with_db_retry(conn, save_people, immediate=True)
        return jsonify(_snapshot(conn))
    finally:
        conn.close()
