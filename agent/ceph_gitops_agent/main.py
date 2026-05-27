"""Agent entry point and daemon lifecycle."""

from __future__ import annotations

from ceph_gitops_agent import __version__

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone

from croniter import croniter

from .models import CephEvent, StateDump

from ._subprocess import build_argv
from .command_map import maybe_refresh_command_map
from .config import AgentConfig, load_agent_config
from .health import HealthServer
from .parser import parse_audit_line, parse_mon_log_line
from .sender import EventSender
from .state_dumper import AgentStateDumper
from .watchers import create_watcher

logger = logging.getLogger(__name__)

# Cache for ceph config log results: (fetch_time, max_version, entries)
_config_log_cache: tuple[float, int, list] | None = None
_CONFIG_LOG_CACHE_TTL = 3.0

DEFAULT_CONFIG_PATHS = [
    "/etc/ceph-gitops/agent-config.yml",
    "./agent-config.yml",
]


def _detect_fsid(ceph_cmd_prefix: str = "", ceph_user: str = "") -> str:
    """Auto-detect cluster FSID via `ceph fsid`."""
    try:
        argv = build_argv(ceph_cmd_prefix, "ceph", "fsid", ceph_user=ceph_user)
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        logger.warning("Could not auto-detect cluster FSID")
    return "unknown"


def _detect_container_runtimes(ceph_cmd_prefix: str) -> list[str]:
    """Return all container runtimes available on the host."""
    found: list[str] = []
    for runtime in ("podman", "docker"):
        try:
            # runtime comes from a hardcoded list — safe to interpolate
            argv = build_argv(ceph_cmd_prefix, "bash", "-c", f"command -v {runtime}")
            result = subprocess.run(
                argv, capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0 and result.stdout.strip():
                found.append(runtime)
        except Exception:
            continue
    return found


def _detect_mon_container(
    ceph_cmd_prefix: str, runtime: str, fsid: str = ""
) -> str | None:
    """Find the cephadm mon container name via docker/podman ps."""
    filter_val = f"name=ceph-{fsid}-mon-" if fsid else "name=ceph-"
    argv = build_argv(
        ceph_cmd_prefix, runtime, "ps", "--no-trunc",
        "--format", "{{.Names}}", "--filter", filter_val,
    )
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=10
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        for name in result.stdout.strip().splitlines():
            name = name.strip().strip("'\"")
            if "-mon-" in name:
                return name
    except Exception:
        logger.debug("Container detection failed for %s", runtime)
    return None


def _detect_log_source(
    ceph_cmd_prefix: str = "", fsid: str = ""
) -> tuple[str, dict[str, str]]:
    """Auto-detect the best available mon log source.

    Priority: mon_log_file > container_log > mon_log_journal > audit_channel.
    """
    # 1. Check for mon log file
    # Wrap in bash -c so the glob expands on the target filesystem
    try:
        argv = build_argv(ceph_cmd_prefix, "bash", "-c", "ls /var/log/ceph/ceph-mon.*.log")
        result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        if result.returncode == 0 and result.stdout.strip():
            path = result.stdout.strip().splitlines()[0]
            logger.info("Auto-detected mon log file: %s", path)
            return ("mon_log_file", {"path": path})
    except Exception:
        logger.debug("Mon log file detection failed")

    # 2. Check for container runtime logs (Docker/Podman)
    for runtime in _detect_container_runtimes(ceph_cmd_prefix):
        container = _detect_mon_container(ceph_cmd_prefix, runtime, fsid)
        if container:
            logger.info(
                "Auto-detected mon container: %s (runtime: %s)", container, runtime
            )
            return ("container_log", {"container": container, "runtime": runtime})

    # 3. Check for journald
    try:
        argv = build_argv(
            ceph_cmd_prefix, "bash", "-c",
            "journalctl -u 'ceph-mon@*' -n 1 --no-pager -o cat",
        )
        result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        if result.returncode == 0 and result.stdout.strip():
            logger.info("Auto-detected mon log via journald")
            return ("mon_log_journal", {"unit": "ceph-mon@*"})
    except Exception:
        logger.debug("Journal detection failed")

    # 4. Fallback
    logger.warning("Could not detect mon log source, falling back to audit_channel")
    return ("audit_channel", {})


def _extract_config_name(command: str) -> str:
    """Extract the config key name from a partially-parsed ceph command.

    e.g. "ceph config set rgw_enable_static_website" -> "rgw_enable_static_website"
         "ceph config rm rgw_enable_static_website client.rgw" -> "rgw_enable_static_website"
    """
    # Match the config key: comes after "config set|rm|reset"
    m = re.search(r"config\s+(?:set|rm|reset)\s+(\S+)", command)
    return m.group(1) if m else ""


async def _fetch_config_log(ceph_cmd_prefix: str, ceph_user: str = "") -> list | None:
    """Fetch ceph config log entries, using a TTL cache to throttle calls."""
    global _config_log_cache

    now = time.monotonic()
    if _config_log_cache is not None:
        fetch_time, _cached_ver, cached_entries = _config_log_cache
        if now - fetch_time < _CONFIG_LOG_CACHE_TTL:
            return cached_entries

    argv = build_argv(
        ceph_cmd_prefix, "ceph", "config", "log", "100", "--format", "json",
        ceph_user=ceph_user,
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        if proc.returncode != 0:
            logger.warning("ceph config log failed: %s", stderr.decode().strip())
            return None

        entries = json.loads(stdout.decode())
    except Exception:
        logger.warning("Failed to query ceph config log", exc_info=True)
        return None

    # Determine max version for watermark
    max_ver = 0
    for entry in entries:
        ver = entry.get("version", 0)
        if ver > max_ver:
            max_ver = ver

    _config_log_cache = (now, max_ver, entries)
    return entries


async def _build_config_event_from_log(
    event_timestamp: datetime,
    config_name: str,
    cluster_name: str,
    cluster_fsid: str,
    ceph_cmd_prefix: str,
    source: str,
    agent_hostname: str,
    ceph_user: str = "",
) -> CephEvent | None:
    """Build a CephEvent for a config change using ``ceph config log``.

    The mon log ``handle_command`` for ``config set`` lacks ``who`` and ``value``
    (intentionally omitted by Ceph to avoid leaking sensitive values in audit).
    ``ceph config log`` has the complete data.
    """
    entries = await _fetch_config_log(ceph_cmd_prefix, ceph_user)
    if entries is None:
        return None

    # Find matching entry by config key name and timestamp proximity
    from .parser import _parse_timestamp

    for entry in entries:
        entry_ts = _parse_timestamp(entry.get("timestamp", ""))
        if entry_ts is None:
            continue

        # Check timestamp proximity (within 2 seconds)
        delta = abs((entry_ts - event_timestamp).total_seconds())
        if delta > 2.0:
            continue

        # Check if any change matches our config key
        for change in entry.get("changes", []):
            change_name = change.get("name", "")  # format: "who/key"
            if "/" not in change_name:
                continue
            who, key = change_name.split("/", 1)
            if key != config_name:
                continue

            # Found a match — build the event
            new_value = change.get("new_value")
            prev_value = change.get("previous_value")

            if new_value is not None and prev_value is not None:
                # Value changed
                command = f"ceph config set {who} {key} {new_value}"
                description = f"set {key} to {new_value} for {who}"
            elif new_value is not None:
                # New value set
                command = f"ceph config set {who} {key} {new_value}"
                description = f"set {key} to {new_value} for {who}"
            else:
                # Value removed
                command = f"ceph config rm {who} {key}"
                description = f"remove {key} for {who}"

            return CephEvent(
                cluster_name=cluster_name,
                cluster_fsid=cluster_fsid,
                timestamp=entry_ts,
                entity="unknown",
                command=command,
                event_type="config",
                scope=who,
                description=description,
                source=source,
                agent_hostname=agent_hostname,
            )

    logger.debug("No matching config log entry for %s", config_name)
    return None


class Agent:
    """Main agent daemon that ties together watcher, parser, sender, and health."""

    def __init__(self, config: AgentConfig) -> None:
        self._config = config
        self._hostname = socket.gethostname()
        self._running = False

        # Resolve FSID
        fsid = config.cluster_fsid
        if fsid == "auto":
            fsid = _detect_fsid(config.watcher.ceph_cmd_prefix, config.watcher.ceph_user)
            logger.info("Auto-detected cluster FSID: %s", fsid)
        self._fsid = fsid

        # Resolve watcher type (auto-detect if needed)
        watcher_type = config.watcher.type
        watcher_kwargs: dict[str, str] = {}
        if watcher_type == "auto":
            watcher_type, extra_kwargs = _detect_log_source(
                config.watcher.ceph_cmd_prefix, fsid=self._fsid
            )
            logger.info("Auto-detected watcher: %s", watcher_type)
            watcher_kwargs.update(extra_kwargs)
        self._watcher_type = watcher_type

        # Create components
        if watcher_type == "log_file":
            watcher_kwargs["path"] = config.watcher.path
        elif watcher_type == "journal":
            watcher_kwargs["unit"] = config.watcher.unit
        elif watcher_type == "mon_log_file" and "path" not in watcher_kwargs:
            watcher_kwargs["path"] = config.watcher.path
        elif watcher_type == "mon_log_journal" and "unit" not in watcher_kwargs:
            watcher_kwargs["unit"] = config.watcher.unit or "ceph-mon@*"
        elif watcher_type == "container_log":
            if "container" not in watcher_kwargs:
                watcher_kwargs["container"] = config.watcher.container
            if "runtime" not in watcher_kwargs:
                runtime = config.watcher.runtime
                if runtime == "auto":
                    runtimes = _detect_container_runtimes(config.watcher.ceph_cmd_prefix)
                    runtime = runtimes[0] if runtimes else "podman"
                watcher_kwargs["runtime"] = runtime
        if config.watcher.ceph_cmd_prefix:
            watcher_kwargs["ceph_cmd_prefix"] = config.watcher.ceph_cmd_prefix
        if config.watcher.ceph_user:
            watcher_kwargs["ceph_user"] = config.watcher.ceph_user
        self._watcher = create_watcher(watcher_type, **watcher_kwargs)

        # Warn if audit_channel is selected on Reef or older (no cmd details)
        if self._watcher_type == "audit_channel":
            from .command_map import get_ceph_version

            ver = get_ceph_version(config.watcher.ceph_cmd_prefix, config.watcher.ceph_user)
            if ver and int(ver.split(".")[0]) < 19:
                logger.warning(
                    "audit_channel may not work on Ceph %s (Reef and older "
                    "do not include command details). Consider setting "
                    "watcher.type to container_log or mon_log_file.",
                    ver,
                )

        self._sender = EventSender(
            server_url=config.server.url,
            token=config.server.token,
            retry_max=config.server.retry_max,
            retry_backoff_seconds=config.server.retry_backoff_seconds,
            queue_path=config.queue.path,
            queue_max_size_mb=config.queue.max_size_mb,
            agent_hostname=self._hostname,
            agent_version=__version__,
        )

        self._health = HealthServer(port=config.health.port)

        # State dumper (if enabled)
        self._state_dumper: AgentStateDumper | None = None
        if config.state_dump.enabled:
            self._state_dumper = AgentStateDumper(
                ceph_cmd_prefix=config.watcher.ceph_cmd_prefix,
                ceph_user=config.watcher.ceph_user,
            )

        # Defaults dump (one-time on startup)
        self._defaults_dump_enabled = config.defaults_dump.enabled
        if self._defaults_dump_enabled and self._state_dumper is None:
            # Need a dumper instance even if periodic state dumps are off
            self._state_dumper = AgentStateDumper(
                ceph_cmd_prefix=config.watcher.ceph_cmd_prefix,
                ceph_user=config.watcher.ceph_user,
            )

    async def run(self) -> None:
        """Main daemon loop."""
        self._running = True

        # Start components
        await self._sender.start()
        await self._health.start()
        await self._watcher.start()

        self._health.set_healthy(True, {"watcher": self._watcher_type})

        # Flush any queued events from previous run
        flushed = await self._sender.flush_queue()
        if flushed:
            logger.info("Flushed %d queued events from previous run", flushed)

        # Refresh write-command allowlist if Ceph version changed
        maybe_refresh_command_map(self._config.watcher.ceph_cmd_prefix, self._config.watcher.ceph_user)

        logger.info(
            "Agent started: cluster=%s fsid=%s watcher=%s",
            self._config.cluster_name,
            self._fsid,
            self._watcher_type,
        )

        # One-time defaults dump on startup
        if self._defaults_dump_enabled:
            await self._run_defaults_dump()

        # Run watcher and (optionally) state dump loop concurrently
        tasks = [self._watch_loop()]
        if self._state_dumper is not None:
            tasks.append(self._state_dump_loop())

        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            logger.info("Agent cancelled")
        finally:
            await self.shutdown()

    async def _watch_loop(self) -> None:
        """Watch for audit events and send them to the server."""
        async for line in self._watcher.watch():
            if not self._running:
                break

            if self._watcher_type in ("mon_log_file", "mon_log_journal", "container_log"):
                event = parse_mon_log_line(
                    line,
                    cluster_name=self._config.cluster_name,
                    cluster_fsid=self._fsid,
                    source=self._watcher_type,
                    agent_hostname=self._hostname,
                )
            else:
                event = parse_audit_line(
                    line,
                    cluster_name=self._config.cluster_name,
                    cluster_fsid=self._fsid,
                    source=self._watcher_type,
                    agent_hostname=self._hostname,
                )

            if event is not None:
                # Enrich config events with full details from ceph config log
                if (
                    event.event_type == "config"
                    and self._watcher_type in ("mon_log_file", "mon_log_journal", "container_log")
                ):
                    config_name = _extract_config_name(event.command)
                    if config_name:
                        enriched = await _build_config_event_from_log(
                            event.timestamp,
                            config_name,
                            self._config.cluster_name,
                            self._fsid,
                            self._config.watcher.ceph_cmd_prefix,
                            self._watcher_type,
                            self._hostname,
                            ceph_user=self._config.watcher.ceph_user,
                        )
                        if enriched is not None:
                            event = enriched

                # Skip unenriched config events. The mon log omits the section
                # and value for `config set`, and `ceph config log` didn't have
                # a matching entry within the ±2s enrichment window. The next
                # state dump will pick this change up via the state-drift path
                # in pr_manager._sync_state_to_pending(), so it's not lost —
                # just deferred. Logged at INFO so it doesn't look alarming.
                if event.event_type == "config" and "?" in event.description:
                    logger.info(
                        "Deferring config event to next state dump (mon log "
                        "lacked details and config-log enrichment window "
                        "didn't match): %s",
                        event.command,
                    )
                    continue

                logger.info(
                    "Detected %s change: %s [%s]",
                    event.event_type,
                    event.description,
                    event.command,
                )
                await self._sender.send(event)

    async def _run_state_dump(self) -> None:
        """Execute a single state dump and send to server."""
        assert self._state_dumper is not None
        logger.info("Running state dump")
        try:
            data = await self._state_dumper.dump()
            if data:
                dump = StateDump(
                    cluster_name=self._config.cluster_name,
                    cluster_fsid=self._fsid,
                    timestamp=datetime.now(timezone.utc),
                    data=data,
                    agent_hostname=self._hostname,
                )
                await self._sender.send_state_dump(dump)
            else:
                logger.warning("State dump returned no data")
        except Exception:
            logger.exception("State dump failed")

    async def _run_defaults_dump(self) -> None:
        """Execute a one-time defaults dump and send to server."""
        assert self._state_dumper is not None
        logger.info("Running defaults dump (one-time)")
        try:
            data = await self._state_dumper.dump_defaults()
            if data:
                dump = StateDump(
                    cluster_name=self._config.cluster_name,
                    cluster_fsid=self._fsid,
                    timestamp=datetime.now(timezone.utc),
                    data=data,
                    agent_hostname=self._hostname,
                )
                await self._sender.send_defaults_dump(dump)
            else:
                logger.warning("Defaults dump returned no data")
        except Exception:
            logger.exception("Defaults dump failed")

    async def _state_dump_loop(self) -> None:
        """Run a state dump immediately on startup, then periodically on cron."""
        assert self._state_dumper is not None
        schedule = self._config.state_dump.schedule

        # Run immediately on startup
        logger.info("Running startup state dump")
        await self._run_state_dump()

        logger.info("State dump loop started with schedule: %s", schedule)
        cron = croniter(schedule, datetime.now(timezone.utc))

        while self._running:
            next_run = cron.get_next(datetime)
            now = datetime.now(timezone.utc)
            delay = (next_run - now).total_seconds()
            if delay > 0:
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    return

            if not self._running:
                break

            await self._run_state_dump()

    async def shutdown(self) -> None:
        """Gracefully shut down all components."""
        self._running = False
        logger.info("Shutting down agent...")
        await self._watcher.stop()
        await self._sender.stop()
        await self._health.stop()
        logger.info("Agent stopped")


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="ceph-gitops agent")
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help="Path to agent config YAML file",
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
    config = load_agent_config(config_path)

    agent = Agent(config)

    loop = asyncio.new_event_loop()

    def _signal_handler() -> None:
        logger.info("Received shutdown signal")
        loop.create_task(agent.shutdown())

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    try:
        loop.run_until_complete(agent.run())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
