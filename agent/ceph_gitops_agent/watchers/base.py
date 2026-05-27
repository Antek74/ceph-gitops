"""Abstract base class for audit event watchers."""

from __future__ import annotations

import abc
from collections.abc import AsyncIterator


class BaseWatcher(abc.ABC):
    """Base class for watchers that detect Ceph audit events.

    Subclasses must implement `watch()` which yields raw audit log lines.
    """

    def __init__(self) -> None:
        self._running = False

    async def start(self) -> None:
        """Called once before watch() begins. Override for setup."""
        self._running = True

    async def stop(self) -> None:
        """Signal the watcher to stop."""
        self._running = False

    @abc.abstractmethod
    async def watch(self) -> AsyncIterator[str]:
        """Yield raw audit log lines as they are detected.

        This should be an infinite async generator that yields lines
        until stop() is called.
        """
        yield ""  # pragma: no cover
