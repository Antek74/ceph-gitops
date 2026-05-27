"""HTTP client for sending events to the central server with retry and local queue."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import httpx

from .constants import API_V1_PREFIX, DEFAULTS_DUMP_PATH, EVENTS_PATH, STATE_DUMP_PATH
from .models import CephEvent, EventBatch, EventResponse, StateDump, StateDumpResponse

logger = logging.getLogger(__name__)


class EventSender:
    """Sends events to the central server with retry and local file-based queue."""

    def __init__(
        self,
        server_url: str,
        token: str,
        retry_max: int = 10,
        retry_backoff_seconds: int = 30,
        queue_path: str = "/var/lib/ceph-gitops/event-queue",
        queue_max_size_mb: int = 100,
        agent_hostname: str = "",
        agent_version: str = "",
    ) -> None:
        self._server_url = server_url.rstrip("/")
        self._token = token
        self._retry_max = retry_max
        self._retry_backoff_seconds = retry_backoff_seconds
        self._queue_path = Path(queue_path)
        self._queue_max_size_mb = queue_max_size_mb
        self._agent_hostname = agent_hostname
        self._agent_version = agent_version
        self._client: httpx.AsyncClient | None = None

    @property
    def _events_url(self) -> str:
        return f"{self._server_url}{API_V1_PREFIX}{EVENTS_PATH}"

    @property
    def _state_dump_url(self) -> str:
        return f"{self._server_url}{API_V1_PREFIX}{STATE_DUMP_PATH}"

    @property
    def _defaults_dump_url(self) -> str:
        return f"{self._server_url}{API_V1_PREFIX}{DEFAULTS_DUMP_PATH}"

    async def start(self) -> None:
        """Initialize the HTTP client."""
        if not self._server_url.startswith("https://"):
            logger.warning(
                "Server URL %s does not use HTTPS — bearer tokens are sent in cleartext",
                self._server_url,
            )
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
            },
        )
        self._queue_path.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Enforce restrictive perms even on pre-existing directories
        os.chmod(self._queue_path, 0o700)

    async def stop(self) -> None:
        """Close the HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    async def send(self, event: CephEvent) -> bool:
        """Send a single event to the server.

        Returns True if the event was accepted by the server.
        On failure, the event is queued locally for retry.
        """
        return await self.send_batch([event])

    async def send_batch(self, events: list[CephEvent]) -> bool:
        """Send a batch of events to the server."""
        batch = EventBatch(
            events=events,
            agent_hostname=self._agent_hostname,
            agent_version=self._agent_version,
        )

        for attempt in range(self._retry_max):
            try:
                if self._client is None:
                    await self.start()
                assert self._client is not None

                response = await self._client.post(
                    self._events_url,
                    content=batch.model_dump_json(),
                )

                if response.status_code == 200:
                    result = EventResponse.model_validate_json(response.content)
                    logger.info(
                        "Sent %d events: %d accepted, %d deduplicated",
                        len(events),
                        result.accepted,
                        result.deduplicated,
                    )
                    return True

                if response.status_code == 401:
                    logger.error("Authentication failed (401). Check agent token.")
                    self._enqueue(events)
                    return False

                logger.warning(
                    "Server returned %d on attempt %d/%d",
                    response.status_code,
                    attempt + 1,
                    self._retry_max,
                )

            except httpx.HTTPError as e:
                logger.warning(
                    "HTTP error on attempt %d/%d: %s",
                    attempt + 1,
                    self._retry_max,
                    e,
                )

            # Backoff before retry
            if attempt < self._retry_max - 1:
                backoff = self._retry_backoff_seconds * (2 ** min(attempt, 4))
                logger.info("Retrying in %ds...", backoff)
                import asyncio
                await asyncio.sleep(backoff)

        # All retries exhausted — queue locally
        logger.error("All retries exhausted, queuing %d events locally", len(events))
        self._enqueue(events)
        return False

    async def send_state_dump(self, dump: StateDump) -> bool:
        """Send a state dump to the server. Single attempt — no retries.

        State dumps run on a schedule, so the next run will naturally retry.
        """
        try:
            if self._client is None:
                await self.start()
            assert self._client is not None

            response = await self._client.post(
                self._state_dump_url,
                content=dump.model_dump_json(),
            )

            if response.status_code == 200:
                result = StateDumpResponse.model_validate_json(response.content)
                logger.info(
                    "State dump sent: accepted=%s committed=%s %s",
                    result.accepted,
                    result.committed,
                    result.message,
                )
                return True

            logger.warning(
                "Server returned %d for state dump, skipping until next schedule",
                response.status_code,
            )
            return False

        except httpx.HTTPError as e:
            logger.warning("Server unreachable for state dump: %s", e)
            return False

    async def send_defaults_dump(self, dump: StateDump) -> bool:
        """Send a defaults dump to the server. Single attempt — no retries.

        Defaults only change on Ceph upgrades, so the next agent restart will retry.
        """
        try:
            if self._client is None:
                await self.start()
            assert self._client is not None

            response = await self._client.post(
                self._defaults_dump_url,
                content=dump.model_dump_json(),
            )

            if response.status_code == 200:
                result = StateDumpResponse.model_validate_json(response.content)
                logger.info(
                    "Defaults dump sent: accepted=%s committed=%s %s",
                    result.accepted,
                    result.committed,
                    result.message,
                )
                return True

            logger.warning(
                "Server returned %d for defaults dump",
                response.status_code,
            )
            return False

        except httpx.HTTPError as e:
            logger.warning("Server unreachable for defaults dump: %s", e)
            return False

    def _enqueue(self, events: list[CephEvent]) -> None:
        """Write events to local file-based queue for later retry."""
        try:
            self._queue_path.mkdir(parents=True, exist_ok=True)

            # Check queue size limit
            total_size = sum(f.stat().st_size for f in self._queue_path.iterdir() if f.is_file())
            if total_size > self._queue_max_size_mb * 1024 * 1024:
                logger.error("Local queue exceeds %dMB limit, dropping events", self._queue_max_size_mb)
                return

            filename = f"events_{int(time.time() * 1000)}.json"
            queue_file = self._queue_path / filename
            data = [e.model_dump(mode="json") for e in events]
            queue_file.write_text(json.dumps(data))
            queue_file.chmod(0o600)
            logger.info("Queued %d events to %s", len(events), queue_file)
        except Exception:
            logger.exception("Failed to enqueue events locally")

    async def flush_queue(self) -> int:
        """Attempt to send all queued events. Returns number of events flushed."""
        if not self._queue_path.exists():
            return 0

        flushed = 0
        queue_files = sorted(self._queue_path.glob("events_*.json"))

        for queue_file in queue_files:
            try:
                data = json.loads(queue_file.read_text())
                events = [CephEvent.model_validate(e) for e in data]

                batch = EventBatch(
                    events=events,
                    agent_hostname=self._agent_hostname,
                    agent_version=self._agent_version,
                )

                if self._client is None:
                    await self.start()
                assert self._client is not None

                response = await self._client.post(
                    self._events_url,
                    content=batch.model_dump_json(),
                )

                if response.status_code == 200:
                    queue_file.unlink()
                    flushed += len(events)
                    logger.info("Flushed %d queued events from %s", len(events), queue_file.name)
                else:
                    logger.warning("Failed to flush %s: HTTP %d", queue_file.name, response.status_code)
                    break  # Stop flushing if server is having issues

            except Exception:
                logger.exception("Error flushing queue file %s", queue_file)
                break

        return flushed
