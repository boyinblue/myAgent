# -*- coding: utf-8 -*-
"""Stale-while-revalidate 캐시 도우미 — /api/photos/facets · /api/faces/people · /api/faces/status.

호출자가 넘긴 평범한 dict 를 저장소로 씁니다. 기존 photos._facets_cache 처럼
`{key: (expires_at, value)}` 모양이어야 하고, 다른 코드·테스트가 그 dict 를 그대로
비우거나 들여다볼 수 있습니다 (직접 clear() 하면 항목만 비고, 진행 중인 계산은
cancel_flight 로 취소합니다).

동작
- 신선한 항목(expires_at > now): 그대로 반환.
- TTL 이 지난 항목: **기다리지 않고** 그 값을 즉시 반환하고, 같은 키를 계산 중인
  스레드가 없으면 데몬 스레드 하나를 띄워 새 값을 계산해 원자적으로 바꿔 끼웁니다
  (한 키에 갱신 스레드는 언제나 하나 — 동시에 여러 개가 돌지 않습니다).
- 키가 바뀌었을 때(family 를 주면): 같은 family(예: facets 의 내용 서명만 바뀌고 가시성·종류는
  같은 키)의 예전 항목이 남아 있으면 그 값을 바로 돌려주고 새 키를 백그라운드에서 계산합니다.
  → 스캐너·AI 처럼 무효화를 부르지 않는 쪽에서 내용이 바뀌어도 다음 요청이 멈추지 않습니다.
- 항목이 아예 없을 때(최초 요청·무효화 직후): 동기로 계산합니다. 같은 키를 여러 요청이
  동시에 비우면 한 요청만 계산하고 나머지는 그 결과를 함께 기다려 받습니다(singleflight).
- 백그라운드 갱신이 실패하면 예전 값을 그대로 두고, 잠깐(backoff) 다시 시도하지 않습니다.
- invalidate() 로 비우면 그때 진행 중이던 계산 결과는 버립니다 — 무효화 전에 시작한
  계산이 끝나서 옛 값을 다시 끼워 넣지 않게 하기 위해서입니다.
"""

import threading
import time

SINGLEFLIGHT_WAIT = 60.0        # 같은 키의 동기 계산을 기다리는 최대 시간(초)
REFRESH_FAILURE_BACKOFF = 2.0   # 백그라운드 갱신 실패 뒤 다시 시도하기까지(초)


class _Flight:
    """한 키의 계산 한 번. 기다리는 요청들은 event 로 결과를 함께 받습니다."""
    __slots__ = ("event", "cancelled")

    def __init__(self):
        self.event = threading.Event()
        self.cancelled = False


def _store(entries, key, expires_at, value, keep):
    """원자적 교체: key 를 맨 뒤(최신)로 옮기고, keep 개를 넘으면 오래된 것부터 버립니다."""
    entries.pop(key, None)
    entries[key] = (expires_at, value)
    limit = max(int(keep), 1)
    while len(entries) > limit:
        victim = next((k for k in entries if k != key), None)
        if victim is None:
            break
        entries.pop(victim, None)


def _family_fallback(entries, key, family):
    """같은 family(내용 서명은 다르지만 가시성·종류는 같은) 중 가장 최근에 저장된 값."""
    try:
        wanted = family(key)
    except Exception:
        return None
    best = None
    for k, v in entries.items():
        if k == key:
            continue
        try:
            if family(k) == wanted and (best is None or v[0] > best[0]):
                best = v
        except Exception:
            continue
    return None if best is None else best[1]


def get_or_compute_swr(entries, lock, inflight, failed, key, ttl, keep, compute,
                       wait=SINGLEFLIGHT_WAIT, backoff=REFRESH_FAILURE_BACKOFF, now_fn=time.time,
                       family=None):
    """TTL + stale-while-revalidate + singleflight 조회.

    entries : {key: (expires_at, value)} 저장소 (호출자 소유 dict)
    lock    : entries·inflight·failed 를 보호하는 Lock (재진입 불가 — compute 안에서 잡지 마세요)
    inflight: {key: _Flight} — 계산 중 표시
    failed  : {key: 다시 시도할 수 있는 시각} — 백그라운드 갱신 실패 뒤 잠시 쉬기
    compute : 인자 없는 함수. 캐시가 비었을 때는 요청 스레드에서, 갱신 때는 백그라운드
              스레드에서 불립니다. 그래서 요청 컨텍스트(flask request 등)에 기대면 안 됩니다.
    family  : (선택) key -> 해시 가능한 값. key 가 바뀌었는데 같은 family 의 예전 항목이 있으면
              그 값을 즉시 돌려주며 새 key 를 백그라운드에서 계산합니다.
    """
    while True:
        now = now_fn()
        owner = None
        hit = None
        stale = None
        with lock:
            hit = entries.get(key)
            if hit is not None and hit[0] > now:
                return hit[1]
            flight = inflight.get(key)
            if hit is not None:
                # TTL 이 지났지만 값이 있음 → 기다리지 않고 이 값을 바로 돌려줍니다
                stale = hit[1]
                if flight is None and now >= failed.get(key, 0.0):
                    flight = inflight[key] = _Flight()
                    owner = "refresh"
            else:
                # 키가 바뀐 경우(내용 서명 변화): 같은 family 의 예전 값이 있으면 즉시 그 값
                fallback = _family_fallback(entries, key, family) if family is not None else None
                if fallback is not None:
                    stale = fallback
                    if flight is None and now >= failed.get(key, 0.0):
                        flight = inflight[key] = _Flight()
                        owner = "refresh"
                elif flight is None:
                    # 캐시가 비어 있음 → 이 요청이 동기 계산을 맡습니다
                    flight = inflight[key] = _Flight()
                    owner = "compute"
        if stale is not None:
            if owner == "refresh":
                _start_refresh(entries, lock, inflight, failed, key, ttl, keep, compute,
                               flight, backoff, now_fn)
            return stale
        if owner == "compute":
            return _compute_and_store(entries, lock, inflight, failed, key, ttl, keep, compute,
                                      flight, now_fn)
        # 다른 요청이 같은 키를 계산 중 → 끝날 때까지 기다렸다가 결과를 함께 받습니다
        flight.event.wait(timeout=wait)
        with lock:
            hit = entries.get(key)
        if hit is not None and hit[0] > now_fn():
            return hit[1]
        # 계산이 실패했거나 시간이 지났으면 다음 바퀴에서 직접 계산을 맡습니다


def _finish(lock, inflight, key, flight):
    """계산이 끝났음을 알립니다 (이미 다른 계산으로 바뀌었으면 건드리지 않음)."""
    with lock:
        if inflight.get(key) is flight:
            inflight.pop(key, None)
    flight.event.set()


def _compute_and_store(entries, lock, inflight, failed, key, ttl, keep, compute, flight, now_fn):
    """캐시가 비었을 때 요청 스레드에서 동기 계산 (실패하면 그대로 올려 보냅니다)."""
    try:
        value = compute()
    except BaseException:
        _finish(lock, inflight, key, flight)
        raise
    expires_at = now_fn() + ttl
    with lock:
        if not flight.cancelled:
            _store(entries, key, expires_at, value, keep)
            failed.pop(key, None)
        if inflight.get(key) is flight:
            inflight.pop(key, None)
    flight.event.set()
    return value


def _start_refresh(entries, lock, inflight, failed, key, ttl, keep, compute, flight, backoff, now_fn):
    """백그라운드 데몬 스레드 하나로 새 값을 계산해 원자적으로 바꿔 끼웁니다."""
    def run():
        try:
            value = compute()
        except BaseException:
            with lock:
                if not flight.cancelled:
                    failed[key] = now_fn() + backoff
                if inflight.get(key) is flight:
                    inflight.pop(key, None)
            flight.event.set()
            return
        expires_at = now_fn() + ttl
        with lock:
            if not flight.cancelled:
                _store(entries, key, expires_at, value, keep)
                failed.pop(key, None)
            if inflight.get(key) is flight:
                inflight.pop(key, None)
        flight.event.set()

    worker = threading.Thread(target=run, name="swr-refresh", daemon=True)
    try:
        worker.start()
    except RuntimeError:   # 스레드를 더 못 만들면 갱신을 포기 (예전 값은 그대로)
        _finish(lock, inflight, key, flight)


def invalidate(entries, lock, inflight, failed=None, key=None):
    """항목을 비우고 진행 중인 계산 결과도 버립니다 (key 없으면 전부)."""
    with lock:
        if key is None:
            entries.clear()
            if failed is not None:
                failed.clear()
            for flight in inflight.values():
                flight.cancelled = True
            inflight.clear()
        else:
            entries.pop(key, None)
            if failed is not None:
                failed.pop(key, None)
            flight = inflight.pop(key, None)
            if flight is not None:
                flight.cancelled = True
