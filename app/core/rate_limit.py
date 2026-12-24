"""In-memory sliding-window rate limiting for authentication endpoints.

Each process keeps its own counters keyed by (endpoint, client IP). Because
state lives in process memory behind a lock, it is correct within one running
process but NOT shared across workers, replicas, or after a restart. A
production deployment with more than one worker or horizontally scaled
instances needs a shared atomic store such as Redis.

The identifier is taken from the immediate peer unless the peer is a
configured trusted proxy, in which case the first untrusted X-Forwarded-For
entry is used. Forwarding headers are never trusted from an untrusted peer,
so clients cannot spoof their address simply by sending X-Forwarded-For.
"""

import math
import threading
import time
from collections import deque
from typing import Callable

from fastapi import HTTPException, Request, status

from app.core.config import settings


def _now() -> float:
    """Current monotonic time (monkeypatched in tests)."""
    return time.monotonic()


class RateLimitExceeded(Exception):
    """Raised when a request exceeds the configured window."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after


class SlidingWindowLimiter:
    """Count requests per key within a sliding time window.

    The check-and-record operation is performed atomically under a lock so
    concurrent requests cannot observe an under-full bucket and all append,
    bypassing the configured maximum. Expired buckets are pruned and the
    number of distinct keys is capped so memory cannot grow without bound.
    """

    def __init__(self, max_keys: int = 10000, cleanup_interval: float = 60.0) -> None:
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, str], deque[float]] = {}
        self._max_keys = max_keys
        self._cleanup_interval = cleanup_interval
        self._last_cleanup = _now()

    def reset(self) -> None:
        """Clear all counters (used by tests)."""
        with self._lock:
            self._hits.clear()
            self._last_cleanup = _now()

    def prune_expired(self, now: float | None = None) -> None:
        """Remove buckets whose entries are all older than the window."""
        now = now if now is not None else _now()
        with self._lock:
            self._prune_locked(now)

    def _prune_locked(self, now: float) -> None:
        window = settings.AUTH_RATE_LIMIT_WINDOW_SECONDS
        cutoff = now - window
        stale = [k for k, b in self._hits.items() if not b or b[0] <= cutoff]
        for k in stale:
            del self._hits[k]
        while len(self._hits) > self._max_keys:
            victim = min(self._hits, key=lambda k: self._hits[k][0])
            del self._hits[victim]

    def check(self, endpoint: str, identifier: str) -> None:
        """Record a request or raise RateLimitExceeded if the limit is hit."""
        key = (endpoint, identifier)
        now = _now()
        with self._lock:
            if (
                now - self._last_cleanup >= self._cleanup_interval
                or len(self._hits) > self._max_keys
            ):
                self._prune_locked(now)
                self._last_cleanup = now

            window = settings.AUTH_RATE_LIMIT_WINDOW_SECONDS
            max_requests = settings.AUTH_RATE_LIMIT_MAX_REQUESTS
            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket
            while bucket and now - bucket[0] >= window:
                bucket.popleft()
            if not bucket:
                del self._hits[key]
                bucket = deque()
                self._hits[key] = bucket
            if len(bucket) >= max_requests:
                retry_after = max(1, math.ceil(bucket[0] + window - now))
                raise RateLimitExceeded(retry_after)
            bucket.append(now)
            while len(self._hits) > self._max_keys:
                victim = min(
                    self._hits, key=lambda k: self._hits[k][0]
                )
                del self._hits[victim]


limiter = SlidingWindowLimiter(max_keys=settings.RATE_LIMIT_MAX_KEYS)


def _client_identifier(request: Request) -> str:
    """Return the client address used for rate limiting.

    Behind a trusted reverse proxy, X-Forwarded-For is inspected only when
    the immediate peer is listed in RATE_LIMIT_TRUSTED_PROXIES, and the
    first untrusted hop from the right is used as the client. Otherwise the
    immediate peer is used, so clients cannot spoof their address.
    """
    peer = request.client.host if request.client else "unknown"
    trusted = {p.strip() for p in settings.RATE_LIMIT_TRUSTED_PROXIES.split(",") if p.strip()}
    if peer in trusted:
        xff = request.headers.get("x-forwarded-for")
        if xff:
            chain = [p.strip() for p in xff.split(",") if p.strip()]
            for ip in reversed(chain):
                if ip not in trusted:
                    return ip
            if chain:
                return chain[0]
    return peer


def rate_limit(endpoint: str) -> Callable[[Request], None]:
    """Build a dependency that rate limits the named endpoint per client IP."""

    def dependency(request: Request) -> None:
        try:
            identifier = _client_identifier(request)
        except AttributeError:
            identifier = "unknown"
        try:
            limiter.check(endpoint, identifier)
        except RateLimitExceeded as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please try again later.",
                headers={"Retry-After": str(exc.retry_after)},
            ) from exc

    return dependency


__all__ = ["limiter", "rate_limit"]