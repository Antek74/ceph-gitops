"""Watcher that tails a Ceph audit log file."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator

from .base import BaseWatcher

logger = logging.getLogger(__name__)


class LogFileWatcher(BaseWatcher):
    """Watch for audit events by tailing an audit log file.

    Fallback watcher that monitors `/var/log/ceph/<cluster>-audit.log`
    or a user-specified path.
    """

    def __init__(self, path: str = "/var/log/ceph/ceph-audit.log",
                 ceph_cmd_prefix: str = "", ceph_user: str = "") -> None:
        super().__init__()
        self._path = path

    async def watch(self) -> AsyncIterator[str]:
        logger.info("Starting log file watcher: %s", self._path)

        while self._running:
            try:
                # Wait for file to exist
                while not os.path.exists(self._path) and self._running:
                    logger.warning("Audit log file not found: %s, retrying in 5s", self._path)
                    await asyncio.sleep(5)

                if not self._running:
                    break

                # Open file and seek to end (only watch new entries)
                with open(self._path) as f:
                    f.seek(0, os.SEEK_END)

                    while self._running:
                        line = f.readline()
                        if line:
                            line = line.strip()
                            if line:
                                yield line
                        else:
                            # No new data, wait briefly
                            await asyncio.sleep(0.5)

                            # Check if file was rotated (inode changed)
                            try:
                                current_stat = os.stat(self._path)
                                fd_stat = os.fstat(f.fileno())
                                if current_stat.st_ino != fd_stat.st_ino:
                                    logger.info("Log file rotated, reopening")
                                    break
                            except FileNotFoundError:
                                logger.warning("Log file disappeared, waiting for recreation")
                                break

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in log file watcher")
                if self._running:
                    await asyncio.sleep(5)
