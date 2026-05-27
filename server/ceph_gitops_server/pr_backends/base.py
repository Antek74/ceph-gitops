"""Abstract base class for PR/MR creation backends."""

from __future__ import annotations

import abc

from ..models import PRInfo


class BasePRBackend(abc.ABC):
    """Base class for creating pull/merge requests on a git hosting platform."""

    @abc.abstractmethod
    async def create_pr(
        self,
        title: str,
        body: str,
        head_branch: str,
        base_branch: str = "main",
    ) -> PRInfo:
        """Create a pull/merge request.

        Args:
            title: PR title
            body: PR description/body (markdown)
            head_branch: Source branch with changes
            base_branch: Target branch to merge into

        Returns:
            PRInfo with the created PR details
        """
        ...

    @abc.abstractmethod
    async def close(self) -> None:
        """Close any open HTTP connections."""
        ...
