"""Pydantic models for ceph-gitops server."""

from __future__ import annotations

import hashlib
from datetime import datetime

from pydantic import BaseModel, Field

from .constants import EVENT_TYPES, SOURCE_AUDIT_CHANNEL


class CephEvent(BaseModel):
    """A single auditable Ceph operation detected by an agent."""

    cluster_name: str = Field(max_length=128, description="Human-readable cluster name")
    cluster_fsid: str = Field(max_length=64, description="Ceph cluster FSID")
    timestamp: datetime = Field(description="When the command was executed (ISO 8601)")
    entity: str = Field(max_length=128, description="cephx entity that ran the command (e.g. client.admin)")
    command: str = Field(max_length=16384, description="Full ceph command string")
    event_type: str = Field(max_length=64, description="Event category (config, crush, pool, auth, etc.)")
    scope: str = Field(default="", max_length=256, description="Affected scope (e.g. osd, global, pool/rbd)")
    description: str = Field(default="", max_length=1024, description="Human-readable description of the change")
    source: str = Field(
        default=SOURCE_AUDIT_CHANNEL,
        max_length=64,
        description="How this event was detected",
    )
    agent_hostname: str = Field(default="", max_length=255, description="Hostname of the agent that detected this")

    def dedup_key(self, window_seconds: int = 5) -> str:
        """Generate a deduplication key for this event."""
        ts_epoch = int(self.timestamp.timestamp())
        ts_window = ts_epoch - (ts_epoch % window_seconds)
        cmd_hash = hashlib.sha256(self.command.encode()).hexdigest()[:16]
        return f"{self.cluster_fsid}:{ts_window}:{cmd_hash}"

    def validate_event_type(self) -> CephEvent:
        if self.event_type not in EVENT_TYPES:
            self.event_type = "cluster"
        return self


class EventBatch(BaseModel):
    """A batch of events sent from an agent to the server."""

    events: list[CephEvent] = Field(max_length=1000)
    agent_hostname: str = Field(default="", max_length=255)
    agent_version: str = Field(default="", max_length=64)


class EventResponse(BaseModel):
    """Response from the server after receiving events."""

    accepted: int = Field(description="Number of events accepted (not deduplicated)")
    deduplicated: int = Field(description="Number of events dropped as duplicates")
    skipped: int = Field(default=0, description="Number of events skipped (non-write commands)")
    errors: list[str] = Field(default_factory=list)


class HealthStatus(BaseModel):
    """Health check response."""

    status: str = "ok"
    version: str = ""
    uptime_seconds: float = 0.0
    details: dict[str, str] = Field(default_factory=dict)


class ClusterStatus(BaseModel):
    """Status information for a tracked cluster."""

    cluster_name: str
    cluster_fsid: str
    last_event_time: datetime | None = None
    total_events_today: int = 0
    active_agents: list[str] = Field(default_factory=list)
    current_branch: str = ""
    last_commit_sha: str = ""


class PRInfo(BaseModel):
    """Information about a created pull request."""

    url: str
    number: int
    title: str
    branch: str
    date: str
    total_commits: int = 0


class WebhookChangePayload(BaseModel):
    """Webhook payload for a real-time change notification."""

    event: str = "change"
    cluster: str
    type: str
    scope: str
    description: str
    entity: str
    command: str
    timestamp: str
    commit_sha: str = ""


class WebhookDailySummaryPayload(BaseModel):
    """Webhook payload for a daily summary notification."""

    event: str = "daily_summary"
    cluster: str
    date: str
    total_changes: int
    changes_by_type: dict[str, int] = Field(default_factory=dict)
    changes_by_entity: dict[str, int] = Field(default_factory=dict)
    pr_url: str = ""


class WebhookErrorPayload(BaseModel):
    """Webhook payload for error notifications."""

    event: str = "error"
    cluster: str
    error_type: str
    message: str
    timestamp: str


class StateDump(BaseModel):
    """Full state dump sent from an agent to the server."""

    cluster_name: str = Field(max_length=128)
    cluster_fsid: str = Field(max_length=64)
    timestamp: datetime
    data: dict[str, str] = Field(
        max_length=64,
        description="Map of dump name to JSON output (e.g. config_dump -> '{...}')",
    )
    agent_hostname: str = Field(default="", max_length=255)


class StateDumpResponse(BaseModel):
    """Response from the server after receiving a state dump."""

    accepted: bool
    committed: bool
    message: str = ""


class TriggerPRRequest(BaseModel):
    """Request to manually trigger PR creation."""

    cluster_name: str = ""


class TriggerDumpRequest(BaseModel):
    """Request to manually trigger a state dump."""

    cluster_name: str = ""
