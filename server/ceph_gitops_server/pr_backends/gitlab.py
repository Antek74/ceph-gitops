"""GitLab Merge Request creation backend."""

from __future__ import annotations

import logging

import httpx

from ..models import PRInfo

from .base import BasePRBackend

logger = logging.getLogger(__name__)


class GitLabPRBackend(BasePRBackend):
    """Create merge requests on GitLab via the REST API."""

    def __init__(
        self,
        token: str,
        url: str = "https://gitlab.com",
        project_id: int = 0,
        base_branch: str = "main",
    ) -> None:
        self._token = token
        self._project_id = project_id
        self._base_branch = base_branch
        self._client = httpx.AsyncClient(
            base_url=url.rstrip("/"),
            headers={
                "PRIVATE-TOKEN": token,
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
            f"/api/v4/projects/{self._project_id}/merge_requests",
            json={
                "title": title,
                "description": body,
                "source_branch": head_branch,
                "target_branch": base,
            },
        )

        if response.status_code == 201:
            data = response.json()
            pr_info = PRInfo(
                url=data["web_url"],
                number=data["iid"],
                title=data["title"],
                branch=head_branch,
                date=data["created_at"][:10],
            )
            logger.info("Created GitLab MR !%d: %s", pr_info.number, pr_info.url)
            return pr_info

        # MR already exists — fetch and update it
        if response.status_code == 409 and "already exists" in response.text.lower():
            return await self._update_existing_mr(title, body, head_branch, base)

        error_msg = response.text
        logger.error("Failed to create GitLab MR: %d %s", response.status_code, error_msg)
        raise RuntimeError(f"GitLab MR creation failed: {response.status_code} {error_msg}")

    async def _update_existing_mr(
        self, title: str, body: str, head_branch: str, base: str
    ) -> PRInfo:
        """Fetch the existing MR for head_branch and update its title/description."""
        list_resp = await self._client.get(
            f"/api/v4/projects/{self._project_id}/merge_requests",
            params={
                "source_branch": head_branch,
                "target_branch": base,
                "state": "opened",
            },
        )
        if list_resp.status_code == 200 and list_resp.json():
            mr = list_resp.json()[0]
            put_resp = await self._client.put(
                f"/api/v4/projects/{self._project_id}/merge_requests/{mr['iid']}",
                json={"title": title, "description": body},
            )
            if put_resp.status_code == 200:
                mr = put_resp.json()
            pr_info = PRInfo(
                url=mr["web_url"],
                number=mr["iid"],
                title=mr["title"],
                branch=head_branch,
                date=mr["created_at"][:10],
            )
            logger.info("GitLab MR !%d already exists, updated: %s", pr_info.number, pr_info.url)
            return pr_info

        raise RuntimeError(
            f"GitLab said MR already exists for {head_branch} but could not find it"
        )

    async def close(self) -> None:
        await self._client.aclose()
