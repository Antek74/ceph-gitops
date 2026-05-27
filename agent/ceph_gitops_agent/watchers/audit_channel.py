"""Watcher that subscribes to the Ceph audit channel via `ceph -w --watch-channel=audit`."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

from .base import BaseWatcher
from .._subprocess import build_argv

logger = logging.getLogger(__name__)


class AuditChannelWatcher(BaseWatcher):
    """Watch for audit events via `ceph -w --watch-channel=audit`.

    This is the primary/recommended watcher. It subscribes to the Ceph
    audit channel and yields each line of output.
    """

    def __init__(self, ceph_cmd_prefix: str = "", ceph_user: str = "") -> None:
        super().__init__()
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
            self._ceph_cmd_prefix, "ceph", "-w", "--watch-channel=audit",
            ceph_user=self._ceph_user,
        )
        logger.info("Starting audit channel watcher: %s", argv)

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
                    if line:
                        yield line

                # Process exited - wait and retry unless stopped
                await self._process.wait()
                if self._running:
                    logger.warning("Audit channel process exited, restarting in 5s...")
                    await asyncio.sleep(5)

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in audit channel watcher")
                if self._running:
                    await asyncio.sleep(5)
