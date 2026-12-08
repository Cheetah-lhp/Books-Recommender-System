"""Stale-while-revalidate helper shared by the recommendation surfaces.

Fresh (age <= soft) entries return directly. Stale entries (soft < age <=
hard) return immediately while one background thread recomputes. Misses
and expired entries compute synchronously, coalesced per key
(singleflight) so concurrent requests do not duplicate the model call.

Cache layout lives in ``app.core.redis_client`` (SWR envelope with
``stored_at``). When Redis is down every call is a miss and compute runs
synchronously, i.e. exactly the pre-SWR behaviour.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

from app.core.redis_client import cache_get_swr, cache_set_swr

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_flights: dict[str, threading.Event] = {}


def _start_background(
    key: str,
    background_compute: Callable[[], Any],
    hard_ttl: int,
    is_valid: Callable[[Any], bool],
) -> None:
    with _lock:
        if key in _flights:
            return
        event = threading.Event()
        _flights[key] = event

    def _run() -> None:
        try:
            payload = background_compute()
            if is_valid(payload):
                cache_set_swr(key, payload, hard_ttl)
        except Exception:
            logger.exception("SWR background refresh failed for %s", key)
        finally:
            with _lock:
                _flights.pop(key, None)
            event.set()

    thread = threading.Thread(target=_run, name=f"swr-{key[:32]}", daemon=True)
    thread.start()


def swr_or_compute(
    key: str,
    compute: Callable[[], Any],
    *,
    soft_seconds: int,
    hard_ttl: int,
    is_valid: Optional[Callable[[Any], bool]] = None,
    background_compute: Optional[Callable[[], Any]] = None,
) -> tuple[Any, str]:
    """Return (payload, state) with state in {"fresh", "stale", "miss"}.

    ``compute`` must be safe to call from a background thread (i.e. use
    its own DB session/connection); ``background_compute`` may differ
    from ``compute`` when the sync path wants to reuse the request's
    session while the background path must open a fresh one.
    """
    valid = is_valid or (lambda p: p is not None)

    cached = cache_get_swr(key)
    if cached is not None:
        payload, age = cached
        if valid(payload):
            if age <= soft_seconds:
                return payload, "fresh"
            if age <= hard_ttl:
                _start_background(key, background_compute or compute, hard_ttl, valid)
                return payload, "stale"
        # Invalid or past the hard cap: fall through to synchronous compute.

    # Miss / expired: singleflight so N concurrent callers share one compute.
    with _lock:
        event = _flights.get(key)
        if event is None:
            event = threading.Event()
            _flights[key] = event
            owner = True
        else:
            owner = False

    if not owner:
        event.wait(timeout=max(10.0, float(hard_ttl) + 30.0))
        cached = cache_get_swr(key)
        if cached is not None and valid(cached[0]):
            return cached[0], "fresh"
        # The owner failed or produced nothing valid; compute ourselves
        # rather than returning an empty result.
        payload = compute()
        if valid(payload):
            cache_set_swr(key, payload, hard_ttl)
        return payload, "miss"

    try:
        payload = compute()
        if valid(payload):
            cache_set_swr(key, payload, hard_ttl)
        return payload, "miss"
    finally:
        with _lock:
            _flights.pop(key, None)
        event.set()


def cache_state_header(state: str) -> str:
    """Map SWR state onto the existing X-Cache header vocabulary."""
    if state == "fresh":
        return "HIT"
    if state == "stale":
        return "STALE"
    return "MISS"


def timing_header(started: float) -> str:
    """Server-Timing value (ms) for the elapsed wall time since ``started``."""
    return f"app;dur={max(0.0, (time.monotonic() - started) * 1000.0):.1f}"
