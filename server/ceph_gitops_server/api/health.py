"""Health and status API endpoints."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends

from ..models import ClusterStatus, HealthStatus
from .events import AuthContext, _verify_token

router = APIRouter()

_start_time = time.monotonic()


@router.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    """Basic health check endpoint (unauthenticated, safe for probes)."""
    from ceph_gitops_server import __version__

    return HealthStatus(
        status="ok",
        version=__version__,
        uptime_seconds=round(time.monotonic() - _start_time, 1),
    )


@router.get("/status", response_model=list[ClusterStatus])
async def status(
    _auth: AuthContext = Depends(_verify_token),
) -> list[ClusterStatus]:
    """Return status for all tracked clusters (requires authentication)."""
    from ..main import get_app_state

    state = get_app_state()
    result = []

    for cluster_cfg in state.config.clusters:
        cs = ClusterStatus(
            cluster_name=cluster_cfg.name,
            cluster_fsid=cluster_cfg.fsid,
            current_branch=state.git_manager.get_current_branch(),
            last_commit_sha=state.git_manager.get_last_commit_sha(),
        )
        result.append(cs)

    return result
