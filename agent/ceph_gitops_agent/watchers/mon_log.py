"""Watchers that monitor Ceph mon debug logs for handle_command entries."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

from .base import BaseWatcher
from .._subprocess import build_argv

logger = logging.getLogger(__name__)


class MonLogFileWatcher(BaseWatcher):
    """Watch for write commands by tailing the mon log file.

    Monitors ``handle_command`` entries in the mon daemon log, which
    contain the full command details for write operations (unlike the
    audit channel on Squid 19.2.x where INF entries lack ``cmd=``).
    """

    def __init__(self, path: str, ceph_cmd_prefix: str = "", ceph_user: str = "") -> None:
        super().__init__()
        self._path = path
        self._ceph_cmd_prefix = ceph_cmd_prefix
        self._ceph_user = ceph_user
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
        argv = build_argv(self._ceph_cmd_prefix, "tail", "-n", "0", "-F", self._path)
        logger.info("Starting mon log file watcher: %s", argv)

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
                    if line and "handle_command" in line:
                        yield line

                await self._process.wait()
                if self._running:
                    logger.warning("Mon log tail process exited, restarting in 5s...")
                    await asyncio.sleep(5)

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in mon log file watcher")
                if self._running:
                    await asyncio.sleep(5)


class MonLogJournalWatcher(BaseWatcher):
    """Watch for write commands via journald mon unit.

    Follows the ceph-mon systemd journal and yields lines containing
    ``handle_command``, which carry the full command details for write ops.
    """

    def __init__(self, unit: str = "ceph-mon@*", ceph_cmd_prefix: str = "", ceph_user: str = "") -> None:
        super().__init__()
        self._unit = unit
        self._ceph_cmd_prefix = ceph_cmd_prefix
        self._ceph_user = ceph_user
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
        argv = build_argv(
            self._ceph_cmd_prefix, "journalctl", "-u", self._unit,
            "-f", "--no-pager", "-o", "cat",
        )
        logger.info("Starting mon log journal watcher: %s", argv)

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
                    if line and "handle_command" in line:
                        yield line

                await self._process.wait()
                if self._running:
                    logger.warning("Mon log journal process exited, restarting in 5s...")
                    await asyncio.sleep(5)

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in mon log journal watcher")
                if self._running:
                    await asyncio.sleep(5)
