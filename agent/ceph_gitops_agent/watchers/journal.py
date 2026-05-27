"""Watcher that reads audit events from systemd journal."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

from .base import BaseWatcher

logger = logging.getLogger(__name__)


class JournalWatcher(BaseWatcher):
    """Watch for audit events via `journalctl -u <unit> -f`.

    Fallback watcher that monitors the ceph-mon systemd journal
    for audit log entries. Does NOT use ceph_cmd_prefix — reads
    directly from the host journal.
    """

    def __init__(self, unit: str = "ceph-mon@*",
                 ceph_cmd_prefix: str = "", ceph_user: str = "") -> None:
        super().__init__()
        self._unit = unit
        self._process: asyncio.subprocess.Process | None = None

    async def stop(self) -> None:
        await super().stop()
        if self._process and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                self._process.kill()

    async def watch(self) -> AsyncIterator[str]:
        argv = ["journalctl", "-u", self._unit, "-f", "--no-pager", "-o", "cat"]
        logger.info("Starting journal watcher: %s", argv)

        while self._running:
            try:
                self._process = await asyncio.create_subprocess_exec(
                    *argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                assert self._process.stdout is not None

                async for raw_line in self._process.stdout:
                    if not self._running:
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    # Filter for audit-related lines
                    if line and "audit" in line.lower():
                        yield line

                await self._process.wait()
                if self._running:
                    logger.warning("Journal process exited, restarting in 5s...")
                    await asyncio.sleep(5)

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in journal watcher")
                if self._running:
                    await asyncio.sleep(5)
