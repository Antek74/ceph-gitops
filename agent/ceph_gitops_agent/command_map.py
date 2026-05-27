"""Generate COMMAND_TYPE_MAP from Ceph's own command descriptions.

Ceph exposes ``get_command_descriptions`` which includes a ``perm`` field
(``"r"`` = read, ``"rw"`` = write) for every command.  We use this to build
a definitive allowlist of write-only commands, classified into event types.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess

from . import constants
from ._subprocess import build_argv, validate_name

logger = logging.getLogger(__name__)

# Subsystem classification by command prefix
_SUBSYSTEM_RULES: list[tuple[str, str]] = [
    ("config ", "config"),
    ("osd crush", "crush"),
    ("osd pool", "pool"),
    ("osd erasure-code-profile", "pool"),
    ("auth ", "auth"),
    ("osd ", "osd"),
    ("mon ", "mon"),
    ("mgr ", "mgr"),
    ("mds ", "mds"),
    ("fs ", "cluster"),
]


def _classify_prefix(prefix: str) -> str | None:
    """Classify a command prefix into an event type string."""
    for rule_prefix, event_type in _SUBSYSTEM_RULES:
        if prefix.startswith(rule_prefix):
            return event_type
    return None


def generate_command_type_map(descriptions: dict) -> dict[str, str]:
    """Build COMMAND_TYPE_MAP from raw ``get_command_descriptions`` output.

    Args:
        descriptions: The JSON dict returned by
            ``ceph tell mon.<name> get_command_descriptions -f json``.

    Returns:
        Dict mapping command prefix to event type string.
    """
    result: dict[str, str] = {}

    for _key, cmd_info in descriptions.items():
        sig = cmd_info.get("sig", [])
        perm = cmd_info.get("perm", "")

        if perm != "rw":
            continue

        # Extract prefix: consecutive plain-string tokens before first parameter
        prefix_parts = []
        for token in sig:
            if isinstance(token, str) and not token.startswith("{"):
                prefix_parts.append(token)
            else:
                break
        prefix = " ".join(prefix_parts)
        if not prefix:
            continue

        subsystem = _classify_prefix(prefix)
        if subsystem is not None:
            result[prefix] = subsystem

    return dict(sorted(result.items()))


def get_ceph_version(ceph_cmd_prefix: str, ceph_user: str = "") -> str | None:
    """Get the running Ceph major.minor.patch version string."""
    argv = build_argv(ceph_cmd_prefix, "ceph", "version", ceph_user=ceph_user)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        if proc.returncode == 0:
            m = re.search(r"ceph version (\d+\.\d+\.\d+)", proc.stdout)
            if m:
                return m.group(1)
    except Exception:
        logger.warning("Could not get ceph version")
    return None


def _get_command_descriptions(ceph_cmd_prefix: str, ceph_user: str = "") -> dict | None:
    """Fetch command descriptions from the running cluster."""
    # First get mon name
    argv = build_argv(ceph_cmd_prefix, "ceph", "mon", "metadata", "--format", "json", ceph_user=ceph_user)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            return None
        mons = json.loads(proc.stdout)
        mon_name = mons[0].get("name", "") if mons else ""
        if not mon_name:
            return None
        validate_name(mon_name)
    except ValueError:
        logger.warning("Mon name %r failed validation, skipping", mon_name)
        return None
    except Exception:
        logger.warning("Could not get mon metadata")
        return None

    # Get command descriptions
    argv = build_argv(
        ceph_cmd_prefix, "ceph", "tell", f"mon.{mon_name}",
        "get_command_descriptions", "--format", "json",
        ceph_user=ceph_user,
    )
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            return None
        return json.loads(proc.stdout)
    except Exception:
        logger.warning("Could not get command descriptions")
        return None


def maybe_refresh_command_map(ceph_cmd_prefix: str = "", ceph_user: str = "") -> None:
    """Check cluster version and regenerate COMMAND_TYPE_MAP if needed.

    Compares the running Ceph version against ``COMMAND_MAP_CEPH_VERSION``.
    If they differ, queries the cluster for command descriptions and
    hot-swaps the map in-place so all importers see the update.
    """
    cluster_ver = get_ceph_version(ceph_cmd_prefix, ceph_user)
    if cluster_ver is None:
        logger.warning("Could not detect Ceph version, using shipped command map")
        return

    if cluster_ver == constants.COMMAND_MAP_CEPH_VERSION:
        logger.info(
            "Ceph version %s matches shipped command map (%d commands)",
            cluster_ver,
            len(constants.COMMAND_TYPE_MAP),
        )
        return

    logger.info(
        "Ceph version %s differs from shipped map (%s), regenerating",
        cluster_ver,
        constants.COMMAND_MAP_CEPH_VERSION,
    )

    descriptions = _get_command_descriptions(ceph_cmd_prefix, ceph_user)
    if descriptions is None:
        logger.warning("Could not fetch command descriptions, using shipped command map")
        return

    new_map = generate_command_type_map(descriptions)
    if not new_map:
        logger.warning("Generated command map is empty, keeping shipped map")
        return

    constants.COMMAND_TYPE_MAP.clear()
    constants.COMMAND_TYPE_MAP.update(new_map)
    constants.COMMAND_MAP_CEPH_VERSION = cluster_ver

    logger.info(
        "Regenerated COMMAND_TYPE_MAP for Ceph %s (%d write commands)",
        cluster_ver,
        len(new_map),
    )
