"""Agent configuration loading and validation."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, model_validator


class WatcherConfig(BaseModel):
    """Configuration for the change detection watcher."""

    type: str = "audit_channel"
    path: str = ""  # For log_file / mon_log_file type
    unit: str = ""  # For journal / mon_log_journal type
    container: str = ""  # For container_log type (mon container name)
    runtime: str = "auto"  # For container_log type: auto, docker, or podman
    ceph_cmd_prefix: str = ""  # Prefix for ceph CLI commands (e.g. "sudo ")
    ceph_user: str = ""  # Ceph auth entity (e.g. "client.gitops-agent")

    @model_validator(mode="after")
    def validate_watcher(self) -> WatcherConfig:
        if self.type == "log_file" and not self.path:
            raise ValueError("watcher.path is required when type is log_file")
        if self.type == "journal" and not self.unit:
            raise ValueError("watcher.unit is required when type is journal")
        if self.type == "mon_log_file" and not self.path:
            raise ValueError("watcher.path is required when type is mon_log_file")
        if self.type == "container_log" and not self.container:
            raise ValueError("watcher.container is required when type is container_log")
        if self.runtime not in ("auto", "docker", "podman"):
            raise ValueError("watcher.runtime must be 'auto', 'docker', or 'podman'")
        return self


class ServerConnectionConfig(BaseModel):
    """Configuration for connecting to the central server."""

    url: str
    token: str = ""
    retry_max: int = 10
    retry_backoff_seconds: int = 30


class QueueConfig(BaseModel):
    """Configuration for local event queue."""

    path: str = "/var/lib/ceph-gitops/event-queue"
    max_size_mb: int = 100


class HealthConfig(BaseModel):
    """Configuration for health check endpoint."""

    port: int = 8081


class StateDumpConfig(BaseModel):
    """Configuration for periodic state dumps sent to the server."""

    enabled: bool = False
    schedule: str = "0 */4 * * *"  # Crontab syntax, default every 4 hours


class DefaultsDumpConfig(BaseModel):
    """Configuration for one-time Ceph default values dump."""

    enabled: bool = True


class AgentConfig(BaseModel):
    """Top-level agent configuration."""

    cluster_name: str = "ceph"
    cluster_fsid: str = "auto"
    watcher: WatcherConfig = Field(default_factory=WatcherConfig)
    server: ServerConnectionConfig
    queue: QueueConfig = Field(default_factory=QueueConfig)
    health: HealthConfig = Field(default_factory=HealthConfig)
    state_dump: StateDumpConfig = Field(default_factory=StateDumpConfig)
    defaults_dump: DefaultsDumpConfig = Field(default_factory=DefaultsDumpConfig)


def _resolve_env_vars(value: str) -> str:
    """Resolve ${ENV_VAR} references in string values."""
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        env_name = value[2:-1]
        return os.environ.get(env_name, value)
    return value


def _resolve_env_recursive(obj: dict | list | str) -> dict | list | str:
    """Recursively resolve environment variable references in config."""
    if isinstance(obj, dict):
        return {k: _resolve_env_recursive(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env_recursive(item) for item in obj]
    if isinstance(obj, str):
        return _resolve_env_vars(obj)
    return obj


def load_agent_config(path: str | Path) -> AgentConfig:
    """Load agent configuration from a YAML file."""
    path = Path(path)
    with open(path) as f:
        raw = yaml.safe_load(f)

    resolved = _resolve_env_recursive(raw)
    return AgentConfig(**resolved)
