"""Per-token sliding-window rate limiter."""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque


class TokenRateLimiter:
    """In-process, per-token sliding-window rate limiter.

    Tracks request counts per token over a 60-second window.
    Thread-safe via a single lock (token map is small — O(clusters)).
    """

    def __init__(self, events_per_minute: int = 600) -> None:
        self._limit = events_per_minute
        self._windows: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, token: str, n_events: int = 1) -> bool:
        """Return True if the request is within the rate limit.

        Automatically records the events if allowed. Returns False (and
        does NOT record) if the limit would be exceeded.
        """
        now = time.monotonic()
        with self._lock:
            win = self._windows[token]
            # Evict entries older than 60 seconds
            while win and now - win[0] > 60.0:
                win.popleft()
            if len(win) + n_events > self._limit:
                return False
            win.extend([now] * n_events)
            return True
