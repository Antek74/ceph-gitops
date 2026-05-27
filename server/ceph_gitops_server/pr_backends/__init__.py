"""Pluggable PR/MR creation backends."""

from .base import BasePRBackend
from .gitea import GiteaPRBackend
from .github import GitHubPRBackend
from .gitlab import GitLabPRBackend

PR_BACKEND_MAP: dict[str, type[BasePRBackend]] = {
    "github": GitHubPRBackend,
    "gitlab": GitLabPRBackend,
    "gitea": GiteaPRBackend,
}


def create_pr_backend(backend_type: str, **kwargs) -> BasePRBackend:
    """Factory function to create a PR backend by type."""
    cls = PR_BACKEND_MAP.get(backend_type)
    if cls is None:
        raise ValueError(f"Unknown PR backend: {backend_type!r}. Must be one of {list(PR_BACKEND_MAP)}")
    return cls(**kwargs)
