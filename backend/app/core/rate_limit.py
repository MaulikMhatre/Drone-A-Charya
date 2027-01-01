"""Redis-backed fixed-window rate limiter with automatic in-memory fallback.

Applies sliding/fixed per-IP + per-route limits for sensitive authentication
endpoints (login, register, password reset, email verification). Fails open
gracefully to an in-process lock-guarded store if Redis is unreachable so unit
tests remain isolated without disabling limits.
"""

from collections import defaultdict, deque
import logging
import threading
import time
from typing import Deque, Dict

from fastapi import HTTPException, Request, status
import redis

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_local_lock = threading.Lock()
_local_buckets: Dict[str, Deque[float]] = defaultdict(deque)
_redis_client: redis.Redis | None = None
_redis_init_attempted = False


def reset_local_rate_limits() -> None:
    """Clears in-memory buckets (useful between isolated pytest test cases)."""
    with _local_lock:
        _local_buckets.clear()


def _get_redis() -> redis.Redis | None:
    global _redis_client, _redis_init_attempted
    if _redis_init_attempted:
        return _redis_client
    _redis_init_attempted = True
    try:
        settings = get_settings()
        client = redis.from_url(
            settings.redis_url,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
            decode_responses=True,
        )
        client.ping()
        _redis_client = client
    except Exception:
        logger.debug("Rate limiter falling back to in-memory store (Redis unavailable).")
        _redis_client = None
    return _redis_client


def client_ip(request: Request) -> str:
    """Returns client IP, honoring X-Forwarded-For only if present."""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first[:64]
    if request.client and request.client.host:
        return request.client.host[:64]
    return "unknown"


def enforce_rate_limit(
    *,
    bucket: str,
    identifier: str,
    limit: int,
    window_seconds: int = 60,
) -> None:
    settings = get_settings()
    if not settings.rate_limit_enabled or limit <= 0:
        return

    key = f"rl:{bucket}:{identifier}"
    r = _get_redis()
    if r is not None:
        try:
            count = int(r.incr(key))
            if count == 1:
                r.expire(key, window_seconds)
            if count > limit:
                ttl = int(r.ttl(key))
                retry_after = max(1, ttl if ttl > 0 else window_seconds)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many requests. Please wait before trying again.",
                    headers={"Retry-After": str(retry_after)},
                )
            return
        except HTTPException:
            raise
        except Exception:
            logger.debug("Redis rate limit check failed; falling back to local memory.")

    now = time.monotonic()
    cutoff = now - window_seconds
    with _local_lock:
        dq = _local_buckets[key]
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            retry_after = max(1, int(window_seconds - (now - dq[0])))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please wait before trying again.",
                headers={"Retry-After": str(retry_after)},
            )
        dq.append(now)
