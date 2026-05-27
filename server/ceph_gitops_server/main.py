"""FastAPI application entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from dataclasses import dataclass, field

import uvicorn
from fastapi import FastAPI

from . import __version__
from .constants import API_V1_PREFIX

from .api import events, health
from .config import ServerConfig, load_server_config
from .dedup import EventDeduplicator
from .git_manager import GitManager
from .notifier import Notifier
from .pr_manager import PRManager
from .rate_limit import TokenRateLimiter
from .scheduler import TaskScheduler
from .defaults_dumper import DefaultsDumper
from .state_dumper import StateDumper

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATHS = [
    "/etc/ceph-gitops/server-config.yml",
    "./server-config.yml",
]


@dataclass
class AppState:
    """Application-wide state holding all initialized components."""

    config: ServerConfig
    git_manager: GitManager
    dedup: EventDeduplicator
    pr_manager: PRManager
    state_dumper: StateDumper
    defaults_dumper: DefaultsDumper
    notifier: Notifier
    scheduler: TaskScheduler
    rate_limiter: TokenRateLimiter
    git_lock: asyncio.Lock
    token_to_fsids_map: dict[str, set[str]] = field(default_factory=dict)


_app_state: AppState | None = None


def get_app_state() -> AppState:
    """Get the global application state. Must be initialized first."""
    assert _app_state is not None, "Application not initialized"
    return _app_state


def create_app(config: ServerConfig) -> FastAPI:
    """Create and configure the FastAPI application."""
    global _app_state

    app = FastAPI(
        title="ceph-gitops-server",
        description="Central API server for ceph-gitops",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # Initialize components
    git_manager = GitManager(
        repo_path=config.git.repo_path,
        remote_url=config.git.remote_url,
        ssh_key_path=config.git.ssh_key_path,
        author_name=config.git.author_name,
        author_email=config.git.author_email,
    )
    git_manager.init_repo()

    dedup = EventDeduplicator(window_seconds=config.dedup.window_seconds)

    notifier = Notifier(config.notifications)

    pr_manager = PRManager(config.pr, git_manager)

    state_dumper = StateDumper(config.state_dump, git_manager)

    defaults_dumper = DefaultsDumper(git_manager)

    git_lock = asyncio.Lock()

    scheduler = TaskScheduler(
        config=config,
        git_manager=git_manager,
        pr_manager=pr_manager,
        notifier=notifier,
        git_lock=git_lock,
    )

    rate_limiter = TokenRateLimiter()

    token_map = config.build_token_to_fsids_map()
    if not token_map:
        logger.warning(
            "No auth tokens configured — all endpoints are accessible without "
            "authentication. Set auth_token in cluster configs to enable auth."
        )

    _app_state = AppState(
        config=config,
        git_manager=git_manager,
        dedup=dedup,
        pr_manager=pr_manager,
        state_dumper=state_dumper,
        defaults_dumper=defaults_dumper,
        notifier=notifier,
        scheduler=scheduler,
        rate_limiter=rate_limiter,
        git_lock=git_lock,
        token_to_fsids_map=token_map,
    )

    # Body-size guard: reject requests larger than 64 MiB before Pydantic parsing.
    # Handles both Content-Length declared sizes and chunked/streaming bodies.
    @app.middleware("http")
    async def limit_body_size(request, call_next):
        from starlette.responses import JSONResponse

        max_body = 64 * 1024 * 1024  # 64 MiB
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > max_body:
            return JSONResponse(
                status_code=413,
                content={"detail": "Request body too large"},
            )
        # Guard chunked/streaming bodies that omit Content-Length
        if request.method in ("POST", "PUT", "PATCH") and not content_length:
            body = b""
            async for chunk in request.stream():
                body += chunk
                if len(body) > max_body:
                    return JSONResponse(
                        status_code=413,
                        content={"detail": "Request body too large"},
                    )
            # Re-attach consumed body so downstream handlers can read it
            request._body = body
        return await call_next(request)

    # Register routes
    app.include_router(health.router, prefix=API_V1_PREFIX)
    app.include_router(events.router, prefix=API_V1_PREFIX)

    @app.on_event("startup")
    async def on_startup() -> None:
        scheduler.start()
        logger.info("Server started")

    @app.on_event("shutdown")
    async def on_shutdown() -> None:
        scheduler.stop()
        await notifier.close()
        await pr_manager.close()
        logger.info("Server stopped")

    return app


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="ceph-gitops server")
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help="Path to server config YAML file",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Log level",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    # Find config file
    config_path = args.config
    if config_path is None:
        for path in DEFAULT_CONFIG_PATHS:
            if os.path.exists(path):
                config_path = path
                break
    if config_path is None:
        logger.error("No config file found. Specify with -c or place at %s", DEFAULT_CONFIG_PATHS)
        sys.exit(1)

    logger.info("Loading config from %s", config_path)
    config = load_server_config(config_path)

    app = create_app(config)

    uvicorn.run(
        app,
        host=config.server.host,
        port=config.server.port,
        log_level=args.log_level.lower(),
    )


if __name__ == "__main__":
    main()
