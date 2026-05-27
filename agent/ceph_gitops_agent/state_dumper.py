"""Agent-side state dumper: runs ceph commands locally and collects output."""

from __future__ import annotations

import asyncio
import json
import logging

from ._subprocess import build_argv, validate_name

logger = logging.getLogger(__name__)

# Same commands the server previously ran via SSH — stored as argv tuples.
STATE_DUMP_COMMANDS: dict[str, tuple[str, ...]] = {
    "config_dump": ("ceph", "config", "dump", "--format=json"),
    "osd_pool_ls_detail": ("ceph", "osd", "pool", "ls", "detail", "--format=json"),
    "osd_crush_dump": ("ceph", "osd", "crush", "dump", "--format=json"),
    "auth_ls": ("ceph", "auth", "ls", "--format=json"),
    "status": ("ceph", "status", "--format=json"),
    "osd_dump": ("ceph", "osd", "dump", "--format=json"),
    "mon_dump": ("ceph", "mon", "dump", "--format=json"),
    "fs_dump": ("ceph", "fs", "dump", "--format=json"),
    "mgr_dump": ("ceph", "mgr", "dump", "--format=json"),
}


class AgentStateDumper:
    """Runs ceph commands locally and collects JSON output for a full state dump."""

    def __init__(self, ceph_cmd_prefix: str = "", ceph_user: str = "") -> None:
        self._cmd_prefix = ceph_cmd_prefix
        self._ceph_user = ceph_user

    # Commands that require broader caps than 'mon allow r'.
    # Skipped when using a dedicated read-only keyring (ceph_user is set).
    _ADMIN_ONLY_COMMANDS = frozenset({"auth_ls"})

    async def dump(self) -> dict[str, str]:
        """Execute all state dump commands and return name->JSON output map."""
        results: dict[str, str] = {}

        for name, cmd_args in STATE_DUMP_COMMANDS.items():
            if self._ceph_user and name in self._ADMIN_ONLY_COMMANDS:
                logger.debug("Skipping %s (read-only keyring: %s)", name, self._ceph_user)
                continue
            argv = build_argv(self._cmd_prefix, *cmd_args, ceph_user=self._ceph_user)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)

                if proc.returncode == 0:
                    results[name] = stdout.decode("utf-8", errors="replace")
                else:
                    logger.warning(
                        "Command %s failed (rc=%d): %s",
                        name,
                        proc.returncode,
                        stderr.decode("utf-8", errors="replace"),
                    )
            except asyncio.TimeoutError:
                logger.warning("Command %s timed out", name)
            except Exception:
                logger.exception("Error running command %s", name)

        return results

    async def dump_defaults(self) -> dict[str, str]:
        """Fetch Ceph default values for all overridden config keys.

        1. Runs ``ceph config dump`` to find overridden keys.
        2. For each unique key, runs ``ceph config help <key>`` to get metadata.
        3. Returns ``{"config_defaults": "<json>", "ceph_version": "<json>"}``.
        """
        # Step 1: get overridden keys
        argv = build_argv(
            self._cmd_prefix, "ceph", "config", "dump", "--format=json",
            ceph_user=self._ceph_user,
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
            if proc.returncode != 0:
                logger.warning(
                    "ceph config dump failed (rc=%d): %s",
                    proc.returncode,
                    stderr.decode("utf-8", errors="replace"),
                )
                return {}
            config_entries = json.loads(stdout.decode("utf-8", errors="replace"))
        except Exception:
            logger.exception("Failed to run ceph config dump for defaults")
            return {}

        # Extract unique key names, tracking which sections each key belongs to
        key_sections: dict[str, list[str]] = {}
        for entry in config_entries:
            name = entry.get("name", "")
            section = entry.get("section", "global")
            if name:
                key_sections.setdefault(name, [])
                if section not in key_sections[name]:
                    key_sections[name].append(section)

        if not key_sections:
            logger.info("No overridden config keys found, skipping defaults dump")
            return {}

        logger.info("Fetching defaults for %d unique config keys", len(key_sections))

        # Step 2: fetch help for each key (throttled)
        sem = asyncio.Semaphore(5)
        help_entries: list[dict] = []

        async def _fetch_help(key: str, sections: list[str]) -> None:
            async with sem:
                try:
                    validate_name(key)
                except ValueError:
                    logger.debug("Skipping config key with invalid name: %r", key)
                    return
                argv = build_argv(
                    self._cmd_prefix, "ceph", "config", "help", key, "--format=json",
                    ceph_user=self._ceph_user,
                )
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *argv,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
                    if proc.returncode == 0:
                        entry = json.loads(stdout.decode("utf-8", errors="replace"))
                        entry["overridden_sections"] = sections
                        help_entries.append(entry)
                    else:
                        logger.debug("ceph config help %s failed: %s", key, stderr.decode().strip())
                except asyncio.TimeoutError:
                    logger.debug("ceph config help %s timed out", key)
                except Exception:
                    logger.debug("Error fetching help for %s", key, exc_info=True)

        await asyncio.gather(*[
            _fetch_help(key, secs) for key, secs in key_sections.items()
        ])

        # Step 3: ceph version
        ver_argv = build_argv(
            self._cmd_prefix, "ceph", "version", "--format=json",
            ceph_user=self._ceph_user,
        )
        ceph_version = "{}"
        try:
            proc = await asyncio.create_subprocess_exec(
                *ver_argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
            if proc.returncode == 0:
                ceph_version = stdout.decode("utf-8", errors="replace")
        except Exception:
            logger.warning("Failed to get ceph version")

        logger.info("Defaults dump: got help for %d/%d keys", len(help_entries), len(key_sections))
        return {
            "config_defaults": json.dumps(help_entries),
            "ceph_version": ceph_version,
        }
