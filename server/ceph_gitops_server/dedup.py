"""Event deduplication for handling multiple agents reporting the same cluster event."""

from __future__ import annotations

import logging
import threading
import time

from .models import CephEvent

logger = logging.getLogger(__name__)


class EventDeduplicator:
    """Deduplicates events from multiple agents.

    When the same config change is seen by multiple mon agents, we only
    want to process it once. Events are deduplicated based on a key derived
    from (cluster_fsid, timestamp_window, command_hash).
    """

    def __init__(
        self,
        window_seconds: int = 5,
        cleanup_interval: int = 60,
        max_entries: int = 50_000,
    ) -> None:
        self._window_seconds = window_seconds
        self._cleanup_interval = cleanup_interval
        self._max_entries = max_entries
        self._seen: dict[str, float] = {}  # dedup_key -> first_seen_time
        self._lock = threading.Lock()
        self._last_cleanup = time.monotonic()
        self._last_overflow_warn = 0.0

    def is_duplicate(self, event: CephEvent) -> bool:
        """Check if this event is a duplicate. Returns True if it should be dropped.

        If the event is new, it is recorded and False is returned.
        """
        key = event.dedup_key(self._window_seconds)
        now = time.monotonic()

        with self._lock:
            # Periodic cleanup of old entries
            if now - self._last_cleanup > self._cleanup_interval:
                self._cleanup(now)

            # Hard cap: force cleanup + eviction if over limit
            if len(self._seen) >= self._max_entries:
                self._cleanup(now)
                if len(self._seen) >= self._max_entries:
                    self._evict_oldest()

            if key in self._seen:
                logger.debug("Duplicate event dropped: %s", key)
                return True

            self._seen[key] = now
            return False

    def _cleanup(self, now: float) -> None:
        """Remove expired entries from the seen set."""
        # Keep entries for 10x the window to handle late-arriving duplicates
        max_age = self._window_seconds * 10
        expired = [k for k, t in self._seen.items() if now - t > max_age]
        for k in expired:
            del self._seen[k]
        self._last_cleanup = now
        if expired:
            logger.debug("Cleaned up %d expired dedup entries", len(expired))

    def _evict_oldest(self) -> None:
        """Evict the oldest half of entries when the hard cap is hit."""
        now = time.monotonic()
        if now - self._last_overflow_warn > 60.0:
            logger.warning(
                "Dedup cache hit hard cap (%d entries), evicting oldest half",
                self._max_entries,
            )
            self._last_overflow_warn = now
        # Sort by timestamp (oldest first) and keep the newer half
        sorted_keys = sorted(self._seen, key=self._seen.__getitem__)
        evict_count = len(sorted_keys) // 2
        for k in sorted_keys[:evict_count]:
            del self._seen[k]

    def stats(self) -> dict[str, int]:
        """Return deduplication statistics."""
        with self._lock:
            return {"tracked_keys": len(self._seen)}
