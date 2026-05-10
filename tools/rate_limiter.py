"""
In-Memory Rate Limiter
=======================
Sliding window rate limiting per IP address.
Applies to: /api/execute, /api/chat, /api/analyze, /api/refresh
Config via .env:
  RATE_LIMIT_ENABLED=true|false (default true)
  RATE_LIMIT_REQUESTS=60   (requests per window)
  RATE_LIMIT_WINDOW_SEC=60 (sliding window in seconds)

No external dependencies — pure Python + threading.
"""

import time
import threading
from collections import defaultdict, deque
from functools import wraps
from flask import request, jsonify
import os

_ENABLED   = os.getenv("RATE_LIMIT_ENABLED", "true").lower() == "true"
_REQUESTS   = int(os.getenv("RATE_LIMIT_REQUESTS", "60"))
_WINDOW_SEC = int(os.getenv("RATE_LIMIT_WINDOW_SEC", "60"))

# Protected endpoints — all others pass through
_PROTECTED_PATHS = frozenset({
    "/api/execute",
    "/api/chat",
    "/api/analyze",
    "/api/refresh",
    "/api/analyze-query",
    "/api/simulate",
})


class _SlidingWindowLimiter:
    """Thread-safe sliding window counter per key."""

    def __init__(self, max_requests: int, window_sec: int):
        self._max    = max_requests
        self._window = window_sec
        self._lock   = threading.Lock()
        self._store: dict[str, deque] = defaultdict(deque)
        self._last_cleanup = time.time()

    def _cleanup(self):
        now = time.time()
        if now - self._last_cleanup < 60:
            return
        self._last_cleanup = now
        cutoff = now - self._window
        for k, d in list(self._store.items()):
            while d and d[0] < cutoff:
                d.popleft()
            if not d:
                del self._store[k]

    def is_allowed(self, key: str) -> tuple[bool, int, float]:
        """
        Returns: (allowed, remaining, retry_after_sec)
        remaining = how many requests left in window
        retry_after = seconds until a slot opens (if denied)
        """
        if not _ENABLED:
            return True, _REQUESTS, 0.0

        self._cleanup()
        now = time.time()
        cutoff = now - self._window

        with self._lock:
            timestamps = self._store[key]

            # Remove expired timestamps
            while timestamps and timestamps[0] < cutoff:
                timestamps.popleft()

            if len(timestamps) >= self._max:
                oldest = timestamps[0]
                retry_after = round(oldest + self._window - now, 1)
                return False, 0, max(retry_after, 0.1)

            timestamps.append(now)
            remaining = self._max - len(timestamps)
            return True, remaining, 0.0


# Singleton
_limiter = _SlidingWindowLimiter(_REQUESTS, _WINDOW_SEC)


def rate_limit(f):
    """
    Decorator: apply rate limiting to the route.
    Returns 429 Too Many Requests with Retry-After header if exceeded.
    """
    @wraps(f)
    def wrapped(*args, **kwargs):
        path = request.path
        if request.method == "OPTIONS":
            return f(*args, **kwargs)
        if path not in _PROTECTED_PATHS:
            return f(*args, **kwargs)

        key = request.headers.get("X-Forwarded-For", request.remote_addr or "unknown")
        key = key.split(",")[0].strip() or "unknown"

        allowed, remaining, retry_after = _limiter.is_allowed(key)

        if not allowed:
            resp = jsonify({
                "success": False,
                "error":   "rate_limit_exceeded",
                "message": f"Too many requests. Retry after {retry_after:.1f}s.",
                "retry_after": retry_after,
            })
            resp.headers["Retry-After"] = str(int(retry_after) + 1)
            resp.headers["X-RateLimit-Limit"] = str(_REQUESTS)
            resp.headers["X-RateLimit-Remaining"] = "0"
            return resp, 429

        resp = f(*args, **kwargs)
        if hasattr(resp, "headers"):
            resp.headers["X-RateLimit-Limit"]    = str(_REQUESTS)
            resp.headers["X-RateLimit-Remaining"] = str(remaining)
        return resp

    return wrapped


def rate_limit_status() -> dict:
    return {
        "enabled":     _ENABLED,
        "max_requests": _REQUESTS,
        "window_sec":   _WINDOW_SEC,
        "protected_paths": sorted(_PROTECTED_PATHS),
    }