"""Scheduler for periodic tasks: PR creation."""

from __future__ import annotations

import asyncio
import logging
from datetime import date

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import ServerConfig
from .git_manager import GitManager
from .notifier import Notifier
from .pr_manager import PRManager

logger = logging.getLogger(__name__)


class TaskScheduler:
    """Manages scheduled tasks using APScheduler."""

    def __init__(
        self,
        config: ServerConfig,
        git_manager: GitManager,
        pr_manager: PRManager,
        notifier: Notifier,
        git_lock: asyncio.Lock | None = None,
    ) -> None:
        self._config = config
        self._git = git_manager
        self._pr_manager = pr_manager
        self._notifier = notifier
        self._git_lock = git_lock or asyncio.Lock()
        self._scheduler = AsyncIOScheduler()
        self._stats: dict[str, dict] = {}  # cluster -> stats

    def start(self) -> None:
        """Start the scheduler with configured jobs."""
        pr_cron = self._config.pr.schedule
        pr_trigger = CronTrigger.from_crontab(pr_cron)
        self._scheduler.add_job(
            self._create_pr,
            trigger=pr_trigger,
            id="create_pr",
            name="Create PR",
        )
        logger.info("Scheduled PR creation: %s", pr_cron)

        self._scheduler.start()
        logger.info("Scheduler started")

    def stop(self) -> None:
        """Stop the scheduler."""
        self._scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")

    def record_event(self, cluster: str, event_type: str, entity: str) -> None:
        """Record an event for statistics."""
        if cluster not in self._stats:
            self._stats[cluster] = {
                "total": 0,
                "by_type": {},
                "by_entity": {},
            }

        stats = self._stats[cluster]
        stats["total"] += 1
        stats["by_type"][event_type] = stats["by_type"].get(event_type, 0) + 1
        stats["by_entity"][entity] = stats["by_entity"].get(entity, 0) + 1

    async def _create_pr(self) -> None:
        """Job: Create PR and send summary notification."""
        logger.info("Running PR creation job")
        try:
            async with self._git_lock:
                pr_info = await self._pr_manager.create_pr()

            # Send summary notifications
            today = date.today().isoformat()
            for cluster, stats in self._stats.items():
                await self._notifier.notify_daily_summary(
                    cluster=cluster,
                    date_str=today,
                    total_changes=stats["total"],
                    changes_by_type=stats["by_type"],
                    changes_by_entity=stats["by_entity"],
                    pr_url=pr_info.url if pr_info else "",
                )

            # Reset stats
            self._stats.clear()

        except Exception as e:
            logger.exception("PR creation failed")
            for cluster_cfg in self._config.clusters:
                await self._notifier.notify_error(
                    cluster=cluster_cfg.name,
                    error_type="pr_creation_failed",
                    message=str(e),
                )

    async def trigger_pr(self) -> dict:
        """Manually trigger PR creation.

        Caller is responsible for holding git_lock if needed.
        """
        pr_info = await self._pr_manager.create_pr()
        if pr_info:
            return {"status": "created", "pr": pr_info.model_dump()}
        return {"status": "no_changes"}
