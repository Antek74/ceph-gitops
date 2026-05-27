"""GitHub PR creation backend."""

from __future__ import annotations

import logging

import httpx

from ..models import PRInfo

from .base import BasePRBackend

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"


class GitHubPRBackend(BasePRBackend):
    """Create pull requests on GitHub via the REST API."""

    def __init__(self, token: str, repo: str, base_branch: str = "main") -> None:
        """
        Args:
            token: GitHub personal access token or app token
            repo: Repository in "owner/repo" format
            base_branch: Default base branch for PRs
        """
        self._token = token
        self._repo = repo
        self._base_branch = base_branch
        self._client = httpx.AsyncClient(
            base_url=GITHUB_API_BASE,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=30.0,
        )

    async def create_pr(
        self,
        title: str,
        body: str,
        head_branch: str,
        base_branch: str = "",
    ) -> PRInfo:
        base = base_branch or self._base_branch

        response = await self._client.post(
            f"/repos/{self._repo}/pulls",
            json={
                "title": title,
                "body": body,
                "head": head_branch,
                "base": base,
            },
        )

        if response.status_code == 201:
            data = response.json()
            pr_info = PRInfo(
                url=data["html_url"],
                number=data["number"],
                title=data["title"],
                branch=head_branch,
                date=data["created_at"][:10],
            )
            logger.info("Created GitHub PR #%d: %s", pr_info.number, pr_info.url)
            return pr_info

        # PR already exists — fetch and update it
        if response.status_code == 422 and "already exists" in response.text:
            return await self._update_existing_pr(title, body, head_branch, base)

        # Handle error
        error_msg = response.text
        logger.error("Failed to create GitHub PR: %d %s", response.status_code, error_msg)
        raise RuntimeError(f"GitHub PR creation failed: {response.status_code} {error_msg}")

    async def _update_existing_pr(
        self, title: str, body: str, head_branch: str, base: str
    ) -> PRInfo:
        """Fetch the existing PR for head_branch and update its title/body."""
        owner = self._repo.split("/")[0]
        list_resp = await self._client.get(
            f"/repos/{self._repo}/pulls",
            params={"head": f"{owner}:{head_branch}", "base": base, "state": "open"},
        )
        if list_resp.status_code == 200 and list_resp.json():
            pr = list_resp.json()[0]
            # Update title and body
            patch_resp = await self._client.patch(
                f"/repos/{self._repo}/pulls/{pr['number']}",
                json={"title": title, "body": body},
            )
            if patch_resp.status_code == 200:
                pr = patch_resp.json()
            pr_info = PRInfo(
                url=pr["html_url"],
                number=pr["number"],
                title=pr["title"],
                branch=head_branch,
                date=pr["created_at"][:10],
            )
            logger.info("GitHub PR #%d already exists, updated: %s", pr_info.number, pr_info.url)
            return pr_info

        raise RuntimeError(
            f"GitHub said PR already exists for {head_branch} but could not find it"
        )

    async def close(self) -> None:
        await self._client.aclose()
