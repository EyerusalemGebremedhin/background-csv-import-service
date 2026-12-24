"""In-memory sliding-window rate limiting for authentication endpoints.

Each process keeps its own counters keyed by (endpoint, client IP). This is
fine for a single-worker deployment; with multiple workers or horizontal
scaling the state is not shared, so an external store would be required.
"""

import time
from collections import defaultdict, deque
from typing import Callable

from fastapi import HTTPException, Request, status

from app.core.config import settings


class RateLimitExceeded(Exception):
    """Raised when a request exceeds the configured window."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after


class SlidingWindowLimiter:
    """Count requests per key within a sliding time window."""

    def __init__(self) -> None:
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def reset(self) -> None:
        """Clear all counters (used by tests)."""
        self._hits.clear()

    def check(self, endpoint: str, identifier: str) -> None:
        """Record a request or raise RateLimitExceeded if the limit is hit."""
        now = time.monotonic()
        window = settings.AUTH_RATE_LIMIT_WINDOW_SECONDS
        max_requests = settings.AUTH_RATE_LIMIT_MAX_REQUESTS
        bucket = self._hits[(endpoint, identifier)]
        while bucket and now - bucket[0] >= window:
            bucket.popleft()
        if len(bucket) >= max_requests:
            retry_after = max(1, int(bucket[0] + window - now) + 1)
            raise RateLimitExceeded(retry_after)
        bucket.append(now)


limiter = SlidingWindowLimiter()


def rate_limit(endpoint: str) -> Callable[[Request], None]:
    """Build a dependency that rate limits the named endpoint per client IP."""

    def dependency(request: Request) -> None:
        try:
            ip = request.client.host if request.client else "unknown"
        except AttributeError:
            ip = "unknown"
        try:
            limiter.check(endpoint, ip)
        except RateLimitExceeded as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please try again later.",
                headers={"Retry-After": str(exc.retry_after)},
            ) from exc

    return dependency


__all__ = ["limiter", "rate_limit"]