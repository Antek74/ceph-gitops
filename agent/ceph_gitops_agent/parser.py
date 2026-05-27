"""Parser for Ceph audit log entries into structured events."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from .constants import COMMAND_TYPE_MAP, SOURCE_MON_LOG
from .models import CephEvent

logger = logging.getLogger(__name__)

# Ceph audit log format (from `ceph -w --watch-channel=audit`):
#   2026-02-10T14:32:15.123456+0000 mon.a (audit) 123 : audit
#     [INF] from='client.12345 1.2.3.4:0/12345'
#     entity='client.admin'
#     cmd=[{"prefix": "config set", "who": "osd", "name": "osd_max_backfills", "value": "2"}]
#     : dispatch
#
# Simplified pattern (also handles log file and journal formats):
AUDIT_PATTERN = re.compile(
    r"(?P<timestamp>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[.\d]*[+\-Z\d:]*)"
    r".*?"
    r"entity='(?P<entity>[^']+)'"
    r".*?"
    r"cmd=(?P<cmd>\[.*?\])"
    r".*?:\s*(?P<action>\w+)",
    re.DOTALL,
)

# Pattern for the JSON-like command prefix
CMD_PREFIX_PATTERN = re.compile(r'"prefix"\s*:\s*"(?P<prefix>[^"]+)"')

# Mon debug log handle_command entries come in two formats:
#
# Bracket/key=value (write ops on Squid 19.2.x):
#   handle_command mon_command([{prefix=config set, name=rgw_enable_static_website}] v 0)
#
# JSON (other ops):
#   handle_command mon_command({"prefix": "config rm", "who": "client.rgw", "name": "foo"} v 0)

# Bracket format: [{ key=value, key2=value2 }]
_MON_LOG_BRACKET_RE = re.compile(
    r"handle_command\s+mon_command\(\[\{(?P<params>[^}]+)\}\]"
)

# JSON format: { "key": "value", ... }
_MON_LOG_JSON_RE = re.compile(
    r"handle_command\s+mon_command\((?P<json>\{[^}]+\})"
)

# Timestamp at start of mon log line
_MON_LOG_TS_RE = re.compile(
    r"(?P<timestamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+[+-]\d{4})"
)

# Pattern to split key=value pairs in bracket format params.
_MON_LOG_KV_PATTERN = re.compile(r"(?P<key>\w+)=(?P<value>.*?)(?=,\s*\w+=|$)")

# Pattern to extract JSON key-value pairs like "key": "value"
_JSON_KV_PATTERN = re.compile(r'"(\w+)"\s*:\s*"([^"]*)"')

# Pattern to extract JSON boolean params like "yes_i_really_really_mean_it": true
_JSON_BOOL_PATTERN = re.compile(r'"(\w+)"\s*:\s*(true|false)')


def _parse_mon_log_params(params_str: str) -> dict[str, str]:
    """Parse 'key=value, key2=value2' from bracket-format handle_command."""
    result = {}
    for m in _MON_LOG_KV_PATTERN.finditer(params_str):
        result[m.group("key").strip()] = m.group("value").strip()
    return result


def _mon_params_to_cmd_str(params: dict[str, str]) -> str:
    """Convert parsed params into a JSON-like cmd string for reuse by helpers."""
    parts = []
    for key, val in params.items():
        parts.append(f'"{key}": "{val}"')
    return "[{" + ", ".join(parts) + "}]"


def parse_mon_log_line(
    line: str,
    cluster_name: str,
    cluster_fsid: str,
    source: str = SOURCE_MON_LOG,
    agent_hostname: str = "",
) -> CephEvent | None:
    """Parse a mon debug log handle_command line into a CephEvent.

    Handles both bracket format ``[{prefix=config set, ...}]`` and
    JSON format ``{"prefix": "config rm", ...}``.

    Returns None if the line is not a handle_command entry or is read-only.
    """
    # Extract timestamp if present
    ts_match = _MON_LOG_TS_RE.search(line)
    timestamp_str = ts_match.group("timestamp") if ts_match else None

    # Try bracket format first, then JSON format
    bracket_match = _MON_LOG_BRACKET_RE.search(line)
    if bracket_match:
        params = _parse_mon_log_params(bracket_match.group("params"))
        cmd_str = _mon_params_to_cmd_str(params)
    else:
        json_match = _MON_LOG_JSON_RE.search(line)
        if not json_match:
            return None
        # JSON format — the existing cmd helpers already parse "key": "value"
        cmd_str = "[" + json_match.group("json") + "]"
        # Extract params dict from JSON for command reconstruction
        params = {}
        for key, val in _JSON_KV_PATTERN.findall(json_match.group("json")):
            params[key] = val

    prefix = params.get("prefix", "")
    if not prefix:
        return None

    # Parse timestamp
    if timestamp_str:
        timestamp = _parse_timestamp(timestamp_str)
    else:
        timestamp = datetime.now(timezone.utc)
    if timestamp is None:
        logger.warning("Could not parse timestamp: %s", timestamp_str)
        return None

    # Reconstruct the full ceph command
    parts = ["ceph", prefix]
    for key, val in params.items():
        if key == "prefix":
            continue
        parts.append(val)
    # Append boolean true params as --flag-name from the raw line
    for key, val in _JSON_BOOL_PATTERN.findall(line):
        if val == "true":
            parts.append(f"--{key.replace('_', '-')}")
    command = " ".join(parts)

    # Classify using existing helpers
    event_type = _classify_command(prefix)
    if event_type is None:
        logger.debug("Skipping unrecognized command prefix: %s", prefix)
        return None

    scope = _extract_scope(prefix, cmd_str)
    description = _build_description(prefix, cmd_str)

    return CephEvent(
        cluster_name=cluster_name,
        cluster_fsid=cluster_fsid,
        timestamp=timestamp,
        entity="unknown",
        command=command,
        event_type=event_type,
        scope=scope,
        description=description,
        source=source,
        agent_hostname=agent_hostname,
    )


def parse_audit_line(
    line: str,
    cluster_name: str,
    cluster_fsid: str,
    source: str = "audit_channel",
    agent_hostname: str = "",
) -> CephEvent | None:
    """Parse a single audit log line into a CephEvent.

    Returns None if the line is not a parseable audit event.
    """
    match = AUDIT_PATTERN.search(line)
    if not match:
        return None

    # Only process successful commands (finished), skip dispatch-only (may have failed)
    action = match.group("action")
    if action != "finished":
        return None

    timestamp_str = match.group("timestamp")
    entity = match.group("entity")
    cmd_str = match.group("cmd")

    # Parse timestamp
    timestamp = _parse_timestamp(timestamp_str)
    if timestamp is None:
        logger.warning("Could not parse timestamp: %s", timestamp_str)
        return None

    # Extract command prefix and reconstruct full command
    command, prefix = _extract_command(cmd_str)
    if not command:
        return None

    # Determine event type and scope from the command prefix
    event_type = _classify_command(prefix)
    if event_type is None:
        logger.debug("Skipping unrecognized command prefix: %s", prefix)
        return None

    scope = _extract_scope(prefix, cmd_str)
    description = _build_description(prefix, cmd_str)

    return CephEvent(
        cluster_name=cluster_name,
        cluster_fsid=cluster_fsid,
        timestamp=timestamp,
        entity=entity,
        command=command,
        event_type=event_type,
        scope=scope,
        description=description,
        source=source,
        agent_hostname=agent_hostname,
    )


def _parse_timestamp(ts_str: str) -> datetime | None:
    """Parse various timestamp formats from Ceph logs."""
    formats = [
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S.%f%z",
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
    ]
    # Normalize timezone: +0000 -> +00:00
    ts_str = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", ts_str)

    for fmt in formats:
        try:
            dt = datetime.strptime(ts_str, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            continue
    return None


def _extract_command(cmd_str: str) -> tuple[str, str]:
    """Extract the full ceph command and prefix from the JSON cmd array.

    Returns (full_command, prefix) or ("", "") if unparseable.
    """
    prefix_match = CMD_PREFIX_PATTERN.search(cmd_str)
    if not prefix_match:
        return ("", "")

    prefix = prefix_match.group("prefix")

    # Reconstruct the full command from JSON fields
    # Extract all key-value pairs from the JSON
    parts = ["ceph", prefix]
    # Find additional parameters (who, name, value, pool, etc.)
    for key, val in _JSON_KV_PATTERN.findall(cmd_str):
        if key == "prefix":
            continue
        parts.append(val)
    # Append boolean true params as --flag-name (e.g. --yes-i-really-really-mean-it)
    for key, val in _JSON_BOOL_PATTERN.findall(cmd_str):
        if val == "true":
            parts.append(f"--{key.replace('_', '-')}")

    return (" ".join(parts), prefix)


def _classify_command(prefix: str) -> str | None:
    """Determine the event type from the command prefix.

    Returns None for unrecognized prefixes (read-only or unknown commands).
    Only commands in the COMMAND_TYPE_MAP allowlist produce an event type.
    """
    for cmd_prefix, event_type in COMMAND_TYPE_MAP.items():
        if prefix.startswith(cmd_prefix):
            return event_type
    return None


def _extract_scope(prefix: str, cmd_str: str) -> str:
    """Extract the scope (affected component) from the command."""
    # For config commands, scope is the "who" field
    who_match = re.search(r'"who"\s*:\s*"([^"]*)"', cmd_str)
    if who_match and prefix.startswith("config"):
        return who_match.group(1)

    # For pool commands, scope is the pool name
    pool_match = re.search(r'"pool"\s*:\s*"([^"]*)"', cmd_str)
    if pool_match:
        return f"pool/{pool_match.group(1)}"

    # Default: use the first word of the prefix
    parts = prefix.split()
    return parts[0] if parts else ""


def _build_description(prefix: str, cmd_str: str) -> str:
    """Build a human-readable description of the change."""
    # Extract relevant fields for description
    params = {}
    for key, val in _JSON_KV_PATTERN.findall(cmd_str):
        if key != "prefix":
            params[key] = val

    if prefix == "config set":
        name = params.get("name", "?")
        value = params.get("value", "?")
        who = params.get("who", "?")
        return f"set {name} to {value} for {who}"

    if prefix == "config rm":
        name = params.get("name", "?")
        who = params.get("who", "?")
        return f"remove {name} for {who}"

    if prefix.startswith("osd pool"):
        pool = params.get("pool", "?")
        action = prefix.split()[-1]  # create, delete, set, etc.
        return f"{action} pool {pool}"

    if prefix.startswith("auth"):
        entity = params.get("entity", "?")
        action = prefix.split()[-1]
        return f"{action} auth for {entity}"

    # Generic: just use the prefix
    param_str = " ".join(f"{k}={v}" for k, v in params.items())
    return f"{prefix} {param_str}".strip()
