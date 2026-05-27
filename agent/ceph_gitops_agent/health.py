"""Health check endpoint for the agent."""

from __future__ import annotations

import asyncio
import logging
import time

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .models import HealthStatus

logger = logging.getLogger(__name__)


class HealthServer:
    """Lightweight HTTP server exposing a health check endpoint."""

    def __init__(self, port: int = 8081) -> None:
        self._port = port
        self._start_time = time.monotonic()
        self._healthy = True
        self._details: dict[str, str] = {}
        self._server: asyncio.Server | None = None

    def set_healthy(self, healthy: bool, details: dict[str, str] | None = None) -> None:
        self._healthy = healthy
        if details:
            self._details.update(details)

    async def _health_handler(self, request: Request) -> JSONResponse:
        from ceph_gitops_agent import __version__

        status = HealthStatus(
            status="ok" if self._healthy else "degraded",
            version=__version__,
            uptime_seconds=round(time.monotonic() - self._start_time, 1),
            details=self._details,
        )
        code = 200 if self._healthy else 503
        return JSONResponse(status.model_dump(), status_code=code)

    async def start(self) -> None:
        app = Starlette(routes=[Route("/health", self._health_handler)])
        config = __import__("uvicorn").Config(app, host="0.0.0.0", port=self._port, log_level="warning")
        server = __import__("uvicorn").Server(config)
        logger.info("Health endpoint listening on port %d", self._port)
        # Run in background
        asyncio.create_task(server.serve())

    async def stop(self) -> None:
        pass  # uvicorn handles shutdown via asyncio task cancellation
