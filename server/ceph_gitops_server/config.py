"""Server configuration loading and validation."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, model_validator

logger = logging.getLogger(__name__)


class ServerListenConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080
    auth_token: str = ""


class ClusterConfig(BaseModel):
    name: str
    fsid: str
    auth_token: str = ""


class GitConfig(BaseModel):
    repo_path: str = "/data/ceph-gitops-repo"
    remote_url: str = ""
    ssh_key_path: str = ""
    author_name: str = "ceph-gitops"
    author_email: str = "ceph-gitops@example.com"


class GitHubPRConfig(BaseModel):
    token: str = ""
    repo: str = ""
    base_branch: str = "main"


class GitLabPRConfig(BaseModel):
    token: str = ""
    url: str = ""
    project_id: int = 0
    base_branch: str = "main"


class GiteaPRConfig(BaseModel):
    url: str = ""
    token: str = ""
    repo: str = ""
    base_branch: str = "main"


class PRConfig(BaseModel):
    backend: str = "github"
    schedule: str = "0 23 * * *"
    github: GitHubPRConfig = Field(default_factory=GitHubPRConfig)
    gitlab: GitLabPRConfig = Field(default_factory=GitLabPRConfig)
    gitea: GiteaPRConfig = Field(default_factory=GiteaPRConfig)

    @model_validator(mode="after")
    def _check_backend_config(self) -> "PRConfig":
        valid_backends = ("github", "gitlab", "gitea")
        if self.backend not in valid_backends:
            raise ValueError(
                f"pr.backend must be one of {valid_backends}, got {self.backend!r}"
            )
        if self.backend == "github":
            if not self.github.token or not self.github.repo:
                raise ValueError(
                    "pr.backend is 'github' but pr.github.token and pr.github.repo are required"
                )
        elif self.backend == "gitlab":
            if not self.gitlab.url or not self.gitlab.token or not self.gitlab.project_id:
                raise ValueError(
                    "pr.backend is 'gitlab' but pr.gitlab.url, pr.gitlab.token, "
                    "and pr.gitlab.project_id are required"
                )
        elif self.backend == "gitea":
            if not self.gitea.url or not self.gitea.token or not self.gitea.repo:
                raise ValueError(
                    "pr.backend is 'gitea' but pr.gitea.url, pr.gitea.token, "
                    "and pr.gitea.repo are required"
                )
        return self


class DedupConfig(BaseModel):
    window_seconds: int = 5


class StateDumpConfig(BaseModel):
    enabled: bool = True


class WebhookConfig(BaseModel):
    name: str
    url: str
    events: list[str] = Field(default_factory=lambda: ["change", "daily_summary", "error"])


class NotificationsConfig(BaseModel):
    webhooks: list[WebhookConfig] = Field(default_factory=list)


class ServerConfig(BaseModel):
    """Top-level server configuration."""

    server: ServerListenConfig = Field(default_factory=ServerListenConfig)
    clusters: list[ClusterConfig] = Field(default_factory=list)
    git: GitConfig = Field(default_factory=GitConfig)
    pr: PRConfig = Field(default_factory=PRConfig)
    dedup: DedupConfig = Field(default_factory=DedupConfig)
    state_dump: StateDumpConfig = Field(default_factory=StateDumpConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)

    def get_cluster_by_fsid(self, fsid: str) -> ClusterConfig | None:
        """Return the cluster config matching the given FSID, or None."""
        for cluster in self.clusters:
            if cluster.fsid == fsid:
                return cluster
        return None

    def build_token_to_fsids_map(self) -> dict[str, set[str]]:
        """Build a reverse lookup from token string to authorized FSIDs.

        Global ``server.auth_token`` maps to all cluster FSIDs.
        Per-cluster tokens map to their specific FSID.
        """
        token_map: dict[str, set[str]] = {}
        all_fsids = {c.fsid for c in self.clusters}

        # Global token covers all clusters
        if self.server.auth_token:
            token_map[self.server.auth_token] = set(all_fsids)

        # Per-cluster tokens
        for cluster in self.clusters:
            if cluster.auth_token:
                token_map.setdefault(cluster.auth_token, set()).add(cluster.fsid)

        return token_map


def _resolve_env_vars(value: str) -> str:
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        env_name = value[2:-1]
        resolved = os.environ.get(env_name)
        if resolved is None:
            logger.warning("Environment variable %s is not set", env_name)
            return value
        return resolved
    return value


def _resolve_env_recursive(obj: dict | list | str) -> dict | list | str:
    if isinstance(obj, dict):
        return {k: _resolve_env_recursive(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env_recursive(item) for item in obj]
    if isinstance(obj, str):
        return _resolve_env_vars(obj)
    return obj


def load_server_config(path: str | Path) -> ServerConfig:
    """Load server configuration from a YAML file."""
    path = Path(path)
    with open(path) as f:
        raw = yaml.safe_load(f)

    resolved = _resolve_env_recursive(raw)
    return ServerConfig(**resolved)
