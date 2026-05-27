"""Gitea PR creation backend."""

from __future__ import annotations

import logging

import httpx

from ..models import PRInfo

from .base import BasePRBackend

logger = logging.getLogger(__name__)


class GiteaPRBackend(BasePRBackend):
    """Create pull requests on Gitea via the REST API."""

    def __init__(
        self,
        token: str,
        url: str = "",
        repo: str = "",
        base_branch: str = "main",
    ) -> None:
        self._token = token
        self._repo = repo
        self._base_branch = base_branch
        self._client = httpx.AsyncClient(
            base_url=url.rstrip("/"),
            headers={
                "Authorization": f"token {token}",
                "Content-Type": "application/json",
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
            f"/api/v1/repos/{self._repo}/pulls",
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
            logger.info("Created Gitea PR #%d: %s", pr_info.number, pr_info.url)
            return pr_info

        # PR already exists — fetch and update it
        if response.status_code == 409 and "already exists" in response.text.lower():
            return await self._update_existing_pr(title, body, head_branch, base)

        error_msg = response.text
        logger.error("Failed to create Gitea PR: %d %s", response.status_code, error_msg)
        raise RuntimeError(f"Gitea PR creation failed: {response.status_code} {error_msg}")

    async def _update_existing_pr(
        self, title: str, body: str, head_branch: str, base: str
    ) -> PRInfo:
        """Fetch the existing PR for head_branch and update its title/body."""
        list_resp = await self._client.get(
            f"/api/v1/repos/{self._repo}/pulls",
            params={"state": "open"},
        )
        if list_resp.status_code == 200:
            for pr in list_resp.json():
                if pr.get("head", {}).get("ref") == head_branch and pr.get("base", {}).get("ref") == base:
                    patch_resp = await self._client.patch(
                        f"/api/v1/repos/{self._repo}/pulls/{pr['number']}",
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
                    logger.info("Gitea PR #%d already exists, updated: %s", pr_info.number, pr_info.url)
                    return pr_info

        raise RuntimeError(
            f"Gitea said PR already exists for {head_branch} but could not find it"
        )

    async def close(self) -> None:
        await self._client.aclose()
