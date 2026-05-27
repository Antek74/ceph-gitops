"""Pydantic models for ceph-gitops agent."""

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
    errors: list[str] = Field(default_factory=list)


class HealthStatus(BaseModel):
    """Health check response."""

    status: str = "ok"
    version: str = ""
    uptime_seconds: float = 0.0
    details: dict[str, str] = Field(default_factory=dict)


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
