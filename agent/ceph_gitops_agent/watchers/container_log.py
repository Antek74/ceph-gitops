"""Watcher that tails Docker/Podman container logs for handle_command entries."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

from .base import BaseWatcher
from .._subprocess import build_argv, validate_name

logger = logging.getLogger(__name__)


class ContainerLogWatcher(BaseWatcher):
    """Watch for write commands via container runtime logs.

    Follows Docker or Podman container logs for a cephadm-managed ceph-mon
    container, yielding lines containing ``handle_command``.
    """

    def __init__(
        self,
        container: str,
        runtime: str = "podman",
        ceph_cmd_prefix: str = "",
        ceph_user: str = "",
    ) -> None:
        super().__init__()
        validate_name(container)
        validate_name(runtime)
        self._container = container
        self._runtime = runtime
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
            self._ceph_cmd_prefix, self._runtime, "logs",
            "-f", "--tail", "0", self._container,
        )
        logger.info("Starting container log watcher: %s", argv)

        while self._running:
            try:
                self._process = await asyncio.create_subprocess_exec(
                    *argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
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
                    logger.warning(
                        "Container log process exited, restarting in 5s..."
                    )
                    await asyncio.sleep(5)

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in container log watcher")
                if self._running:
                    await asyncio.sleep(5)
