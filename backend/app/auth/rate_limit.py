"""In-process sliding-window rate limiting per IP, user ID, and API key ID."""

from __future__ import annotations

from collections import deque
import threading
import time
from typing import Deque, Dict, Tuple

from fastapi import HTTPException, status


class SlidingWindowRateLimiter:
    """Thread-safe sliding window rate limiter with per-bucket TTL eviction."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: Dict[str, Deque[float]] = {}

    def check(self, bucket: str, *, max_requests: int, window_seconds: float) -> Tuple[bool, float]:
        """Record a hit and return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            dq = self._hits.get(bucket)
            if dq is None:
                dq = deque()
                self._hits[bucket] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= max_requests:
                retry_after = max(1.0, window_seconds - (now - dq[0])) if dq else window_seconds
                return False, retry_after
            dq.append(now)
            if len(self._hits) > 10000:
                stale = [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]
                for k in stale[:2000]:
                    self._hits.pop(k, None)
            return True, 0.0

    def enforce(self, bucket: str, *, max_requests: int, window_seconds: float, detail: str = "Rate limit exceeded") -> None:
        allowed, retry_after = self.check(bucket, max_requests=max_requests, window_seconds=window_seconds)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail,
                headers={"Retry-After": str(int(round(retry_after)))},
            )

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = SlidingWindowRateLimiter()
