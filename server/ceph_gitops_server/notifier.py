"""Webhook notification sender."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import httpx

from .models import (
    CephEvent,
    WebhookChangePayload,
    WebhookDailySummaryPayload,
    WebhookErrorPayload,
)

from .config import NotificationsConfig

logger = logging.getLogger(__name__)


class Notifier:
    """Sends webhook notifications for change events, summaries, and errors."""

    def __init__(self, config: NotificationsConfig) -> None:
        self._config = config
        self._client = httpx.AsyncClient(timeout=15.0)

    async def notify_change(self, event: CephEvent, commit_sha: str = "") -> None:
        """Send a real-time change notification."""
        payload = WebhookChangePayload(
            cluster=event.cluster_name,
            type=event.event_type,
            scope=event.scope,
            description=event.description,
            entity=event.entity,
            command=event.command,
            timestamp=event.timestamp.isoformat(),
            commit_sha=commit_sha,
        )
        await self._send("change", payload.model_dump())

    async def notify_daily_summary(
        self,
        cluster: str,
        date_str: str,
        total_changes: int,
        changes_by_type: dict[str, int],
        changes_by_entity: dict[str, int],
        pr_url: str = "",
    ) -> None:
        """Send a daily summary notification."""
        payload = WebhookDailySummaryPayload(
            cluster=cluster,
            date=date_str,
            total_changes=total_changes,
            changes_by_type=changes_by_type,
            changes_by_entity=changes_by_entity,
            pr_url=pr_url,
        )
        await self._send("daily_summary", payload.model_dump())

    async def notify_error(
        self,
        cluster: str,
        error_type: str,
        message: str,
    ) -> None:
        """Send an error notification."""
        payload = WebhookErrorPayload(
            cluster=cluster,
            error_type=error_type,
            message=message,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        await self._send("error", payload.model_dump())

    async def _send(self, event_type: str, payload: dict) -> None:
        """Send payload to all webhooks subscribed to this event type."""
        for webhook in self._config.webhooks:
            if event_type not in webhook.events:
                continue

            try:
                response = await self._client.post(
                    webhook.url,
                    json=payload,
                    headers={"Content-Type": "application/json"},
                )
                if response.status_code < 300:
                    logger.info("Webhook %s notified (%s)", webhook.name, event_type)
                else:
                    logger.warning(
                        "Webhook %s returned %d for %s",
                        webhook.name,
                        response.status_code,
                        event_type,
                    )
            except httpx.HTTPError as e:
                logger.error("Webhook %s failed for %s: %s", webhook.name, event_type, e)

    async def close(self) -> None:
        """Close the HTTP client."""
        await self._client.aclose()
