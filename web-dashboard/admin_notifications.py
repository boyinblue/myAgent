# -*- coding: utf-8 -*-
"""🔔 관리자 전용 알림 (GET /api/admin/notifications)

가짜 알림은 만들지 않고, 이미 있는 기록·캐시만 읽어 지금 확인이 필요한 것을 모읍니다:
  - 최근 1시간 외부 스캔 차단 (access_log: auto_blocked / blocked)
  - 지금 잠금 중인 계정 (users.db locked_until > now)
  - 아직 처리되지 않은 VOC (github_status = pending | failed)
  - 라즈베리파이 온도·쓰로틀 경고 (pi_metrics 캐시가 있을 때만 — 새로 측정하지 않음)
  - 디스크 경고 (office 디스크 캐시가 최근 것이 있을 때만 — 연결 끊김·용량 부족)
  - 백업 실패·지연 (drive_backup / disk_backup 상태 파일이 있을 때만)
  - 사진 스캔이 새로 찾은, 그림이 같은 사본 (photo_auto_log: same_copy_found · 정리하면 사라짐)
  - 자동 중복 정리가 충돌·애매함으로 보류한 쌍 (photo_auto_log: auto_dedupe_conflict · 정리하면 사라짐)

각 항목: {id, level(info|warning|critical), icon, title, detail, target:{tab, card}, sticky, created_at, ts_text}
프론트(admin_notifications.js)는 id 기준으로 이미 닫은 알림을 기억하고 새 알림만 토스트로 띄웁니다.
"""

import time
from datetime import datetime, timezone

SCAN_WINDOW_SECONDS = 3600
DISK_CACHE_MAX_AGE = 600          # office 디스크 캐시가 이보다 오래되면 쓰지 않습니다
BACKUP_STALE_HOURS = 36           # 마지막 성공이 이보다 오래되면 지연 알림
VOC_OPEN_STATUSES = ("pending", "failed")


def _hour_bucket(now):
    return time.strftime("%Y-%m-%dT%H", time.localtime(now))


def _noti(nid, level, icon, title, detail="", *, target=None, sticky=False, created_at=None):
    created = created_at if created_at is not None else time.time()
    return {
        "id": str(nid),
        "level": level,
        "icon": icon,
        "title": title,
        "detail": detail or "",
        "target": target or {},
        "sticky": bool(sticky),
        "created_at": created,
        "ts_text": time.strftime("%Y-%m-%d %H:%M", time.localtime(created)),
    }


def _scan_block_notifications(now):
    import access_log
    events = access_log.load_events(now=int(now))
    cutoff = int(now) - SCAN_WINDOW_SECONDS
    recent = [e for e in events
              if int(e.get("ts") or 0) >= cutoff and e.get("outcome") in ("auto_blocked", "blocked")]
    if not recent:
        return []
    latest = max(recent, key=lambda e: int(e.get("ts") or 0))
    ips = sorted({str(e.get("ip") or "?") for e in recent})
    detail = ips[0] + (f" 외 {len(ips) - 1}개 IP" if len(ips) > 1 else "") + f" · {latest.get('path') or '/'}"
    return [_noti(
        f"scan-block:{int(latest.get('ts') or now)}", "warning", "🛡️",
        f"외부 스캔 차단 {len(recent)}건 (최근 1시간)", detail,
        target={"tab": "settings", "card": "settingsCardExtAlert"},
        created_at=int(latest.get("ts") or now),
    )]


def _locked_account_notifications(now):
    import users
    rows = users.list_users()
    locked = [u for u in rows if u.get("is_locked")]
    if not locked:
        return []
    names = ", ".join(str(u.get("username") or "") for u in locked[:3])
    latest_until = max(float(u.get("locked_until") or 0) for u in locked)
    return [_noti(
        f"account-locked:{names}:{int(latest_until)}", "warning", "🔐",
        f"잠금 중인 계정 {len(locked)}개",
        f"{names} · {time.strftime('%H:%M', time.localtime(latest_until))}까지 잠금",
        target={"tab": "settings", "card": "settingsCardUserAdmin"},
        created_at=now,
    )]


def _voc_notifications(now):
    import voc
    items = voc._load_items()
    open_items = [i for i in items if str(i.get("github_status") or "") in VOC_OPEN_STATUSES]
    if not open_items:
        return []
    latest = open_items[0]
    return [_noti(
        f"voc-open:{latest.get('id')}", "info", "💬",
        f"미처리 VOC {len(open_items)}건", str(latest.get("title") or "")[:80],
        target={"tab": "settings", "card": "settingsCardVoc"},
        created_at=now,
    )]


def _pi_notifications(now):
    import pi_metrics
    latest = pi_metrics.DEFAULT_STORE.latest()   # 캐시만 읽습니다 (새로 재지 않음)
    if not isinstance(latest, dict):
        return []
    out = []
    bucket = _hour_bucket(now)
    temp = latest.get("temp_c")
    try:
        temp = float(temp) if temp is not None else None
    except (TypeError, ValueError):
        temp = None
    if temp is not None and temp >= 80:
        out.append(_noti(
            f"pi-temp-hot:{bucket}", "warning", "🌡️",
            f"라즈베리파이 온도 {temp:.0f}°C (과열 주의)",
            "80°C 이상 — 쓰로틀·냉각 상태를 확인하세요",
            target={"tab": "dashboard"}, created_at=now,
        ))
    if latest.get("throttled_now"):
        out.append(_noti(
            f"pi-throttle:{bucket}", "warning", "🌡️",
            "라즈베리파이 쓰로틀 감지", "전원·온도 때문에 클럭이 제한되고 있습니다",
            target={"tab": "dashboard"}, created_at=now,
        ))
    return out


def _disk_notifications(now):
    import office
    data = office._cache.get("data")
    at = float(office._cache.get("at") or 0)
    if not isinstance(data, dict) or not at or (now - at) > DISK_CACHE_MAX_AGE:
        return []
    out = []
    bucket = _hour_bucket(now)
    for s in data.get("storage") or []:
        if not isinstance(s, dict):
            continue
        if s.get("configured") is False:      # 설정 안 된 Backup 자리
            continue
        name = str(s.get("label") or s.get("name") or "디스크")
        key = str(s.get("name") or name)
        if s.get("connected") is False:
            out.append(_noti(
                f"disk-down:{key}:{bucket}", "warning", "💾",
                f"디스크 연결 끊김: {name}", "사무실 디스크 상태를 확인하세요",
                target={"tab": "dashboard"}, created_at=now,
            ))
            continue
        total, used = s.get("total"), s.get("used")
        try:
            if total and used is not None and float(total) > 0 and float(used) / float(total) >= 0.9:
                pct = round(float(used) / float(total) * 100)
                out.append(_noti(
                    f"disk-full:{key}:{bucket}", "warning", "💾",
                    f"디스크 공간 부족: {name} {pct}%", "여유 공간을 확인하세요",
                    target={"tab": "dashboard"}, created_at=now,
                ))
        except (TypeError, ValueError):
            pass
    return out


def _backup_notifications(now):
    out = []
    bucket = _hour_bucket(now)
    try:
        import drive_backup as drive
        status = drive.current_status() or {}
        if status.get("state") == "failed":
            out.append(_noti(
                f"backup-failed:{bucket}", "warning", "☁️", "Drive 백업 실패",
                str(status.get("message") or "")[:100],
                target={"tab": "settings", "card": "settingsCardBackup"}, created_at=now,
            ))
        last = status.get("last_backup_at")
        if last:
            try:
                when = datetime.fromisoformat(str(last))
                if when.tzinfo is not None:
                    when = when.astimezone().replace(tzinfo=None)
                age_h = (datetime.now() - when).total_seconds() / 3600.0
                if age_h > BACKUP_STALE_HOURS:
                    out.append(_noti(
                        f"backup-stale:{bucket}", "info", "☁️",
                        f"Drive 백업 {int(age_h)}시간째 없음",
                        f"마지막 성공: {str(last).replace('T', ' ')[:16]}",
                        target={"tab": "settings", "card": "settingsCardBackup"}, created_at=now,
                    ))
            except (TypeError, ValueError):
                pass
    except Exception:
        pass
    try:
        import disk_backup
        st = disk_backup.read_status() or {}
        if st.get("state") == "failed":
            out.append(_noti(
                f"disk-backup-failed:{bucket}", "warning", "💾", "SD카드 백업 실패",
                str(st.get("message") or "")[:100],
                target={"tab": "dashboard"}, created_at=now,
            ))
    except Exception:
        pass
    return out


def _same_copy_notifications(now):
    import photo_diff
    import photos
    conn, _ = photos._db()
    if conn is None:
        return []
    try:
        count, last = photo_diff.new_copies(conn, datetime.fromtimestamp(now, timezone.utc))
    finally:
        conn.close()
    if not count:
        return []
    return [_noti(
        f"same-copies:{last}", "info", "🟰", f"그림이 같은 사본 {count}장을 새로 찾음",
        "눌러서 비교하고 한 장만 남기세요. 저절로 정리하지는 않습니다",
        target={"tab": "settings", "card": "settingsCardPhotoCleanup", "open": "openSamePictureView"},
        sticky=True, created_at=now,   # 화면을 보지 않을 때 떴다 사라지지 않게 닫을 때까지 둡니다
    )]


def _auto_dedupe_conflict_notifications(now):
    """자동 중복 정리가 충돌·애매함으로 보류한 쌍 — 직접 확인하도록 알립니다 (무시·해소하면 사라짐)."""
    import photo_auto_dedupe
    import photos
    conn, _ = photos._db()
    if conn is None:
        return []
    try:
        info = photo_auto_dedupe.open_conflicts(conn, datetime.fromtimestamp(now, timezone.utc))
    finally:
        conn.close()
    if not info["count"]:
        return []
    parts = []
    if info["heic"]:
        parts.append(f"HEIC·JPG {info['heic']}건")
    if info["other"]:
        parts.append(f"크기 다른 사본 {info['other']}건")
    target = {"tab": "settings", "card": "settingsCardPhotoCleanup"}
    target["open"] = "openHeicPairsCheckView" if info["heic"] else "openSimilarListView"
    return [_noti(
        f"auto-dedupe-conflict:{info['last_id']}", "info", "♻️",
        f"자동 중복 정리 보류 {info['count']}건 — 직접 확인 필요",
        " · ".join(parts) + " · 충돌이 있어 자동으로 옮기지 않았습니다",
        target=target, sticky=True, created_at=now,
    )]


_SOURCES = (
    _scan_block_notifications,
    _locked_account_notifications,
    _voc_notifications,
    _pi_notifications,
    _disk_notifications,
    _backup_notifications,
    _same_copy_notifications,
    _auto_dedupe_conflict_notifications,
)


def collect(now=None):
    """지금 확인이 필요한 관리자 알림 목록. 각 원천의 오류는 조용히 건너뜁니다."""
    now = time.time() if now is None else float(now)
    items = []
    for source in _SOURCES:
        try:
            items.extend(source(now) or [])
        except Exception:
            continue
    return items
