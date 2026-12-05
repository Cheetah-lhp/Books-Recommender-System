import json
import logging
import re
import time
from typing import Any, Optional

from app.core.config import settings

logger = logging.getLogger("brs.redis")
_client = None
_failed_until = 0.0  # retry window instead of a permanent latch: a blip no longer kills caching forever
_GLOB_RE = re.compile(r"([*?\[\]\\])")
_RETRY_SECONDS = 30.0


def _mark_failed() -> None:
    global _failed_until
    _failed_until = time.monotonic() + _RETRY_SECONDS


def get_redis():
    """Return Redis client or None when unavailable (graceful degrade, retries after 30s)."""
    global _client
    if not settings.REDIS_ENABLED or time.monotonic() < _failed_until:
        return None
    if _client is not None:
        return _client
    try:
        import redis

        client = redis.Redis.from_url(
            settings.REDIS_URL, decode_responses=True, socket_connect_timeout=1, socket_timeout=2
        )
        client.ping()
        _client = client
        return _client
    except Exception as exc:
        logger.warning("Redis unavailable, caching disabled: %s", exc)
        _mark_failed()
        return None


def cache_get_json(key: str) -> Optional[Any]:
    client = get_redis()
    if not client:
        return None
    try:
        raw = client.get(key)
        if raw is None:
            return None
        return json.loads(raw)
    except Exception:
        return None


def cache_set_json(key: str, value: Any, ttl: int) -> bool:
    client = get_redis()
    if not client:
        return False
    try:
        client.setex(key, ttl, json.dumps(value, default=str))
        return True
    except Exception:
        return False


def cache_mget_json(keys: list[str]) -> dict[str, Any]:
    """Fetch multiple JSON keys in one Redis MGET round-trip.

    Returns a dict mapping only keys that existed and parsed cleanly.
    Degrades gracefully to {} when Redis is unavailable.
    """
    if not keys:
        return {}
    client = get_redis()
    if not client:
        return {}
    try:
        raw_values = client.mget(keys)
    except Exception:
        return {}
    result: dict[str, Any] = {}
    for key, raw in zip(keys, raw_values):
        if raw is None:
            continue
        try:
            result[key] = json.loads(raw)
        except Exception:
            continue
    return result


def cache_mset_json(mapping: dict[str, Any], ttl: int) -> int:
    """Write multiple JSON keys with TTL in one pipelined Redis round-trip."""
    if not mapping or ttl <= 0:
        return 0
    client = get_redis()
    if not client:
        return 0
    try:
        pipe = client.pipeline(transaction=False)
        count = 0
        for key, value in mapping.items():
            pipe.setex(key, ttl, json.dumps(value, default=str))
            count += 1
        pipe.execute()
        return count
    except Exception:
        return 0


def cache_delete(*keys: str) -> int:
    if not keys:
        return 0
    client = get_redis()
    if not client:
        return 0
    try:
        return int(client.delete(*keys))
    except Exception:
        return 0


_SWR_MARKER = "__swr__"


def cache_get_swr(key: str) -> Optional[tuple[Any, float]]:
    """Return (payload, age_seconds) for an SWR envelope entry, else None.

    Plain (pre-SWR) values are treated as a miss so old entries migrate
    to the envelope on their next write instead of being served forever.
    """
    client = get_redis()
    if not client:
        return None
    try:
        raw = client.get(key)
        if raw is None:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get(_SWR_MARKER) != 1:
            return None
        stored_at = float(data.get("stored_at") or 0.0)
        return data.get("payload"), max(0.0, time.time() - stored_at)
    except Exception:
        return None


def cache_set_swr(key: str, value: Any, ttl: int) -> bool:
    client = get_redis()
    if not client:
        return False
    try:
        envelope = {_SWR_MARKER: 1, "stored_at": time.time(), "payload": value}
        client.setex(key, ttl, json.dumps(envelope, default=str))
        return True
    except Exception:
        return False


def cache_version(key: str) -> int:
    client = get_redis()
    if not client:
        return 0
    try:
        raw = client.get(key)
        return int(raw or 0)
    except Exception:
        return 0


def cache_bump_version(key: str) -> int:
    """Bump a per-user version counter; stale keys are left to expire.

    Bumping (instead of deleting) avoids the race where an in-flight
    computation re-populates a just-invalidated key with old signals.
    """
    client = get_redis()
    if not client:
        return 0
    try:
        return int(client.incr(key))
    except Exception:
        return 0


def cache_delete_prefix(prefix: str) -> int:
    if not prefix:
        return 0
    client = get_redis()
    if not client:
        return 0
    escaped = _GLOB_RE.sub(r"\\\1", prefix)
    try:
        deleted = 0
        batch: list[str] = []
        for key in client.scan_iter(match=f"{escaped}*", count=100):
            batch.append(key)
            if len(batch) >= 500:
                deleted += int(client.delete(*batch))
                batch.clear()
        if batch:
            deleted += int(client.delete(*batch))
        return deleted
    except Exception:
        return 0


def cache_header(hit: bool) -> str:
    return "HIT" if hit else "MISS"
