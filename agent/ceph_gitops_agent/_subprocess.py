"""Subprocess helpers for safe command construction (no shell=True)."""

from __future__ import annotations

import re
import shlex

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def build_argv(prefix: str, *args: str, ceph_user: str = "") -> list[str]:
    """Build a safe argv list from a prefix string and explicit arguments.

    ``prefix`` is split with :func:`shlex.split` (handles multi-token prefixes
    like ``"nsenter -t 1 -m -- sudo"``).  The remaining *args* are appended
    verbatim — no shell interpretation.

    When *ceph_user* is non-empty **and** the first element of *args* is
    ``"ceph"``, ``--name <ceph_user>`` is inserted right after ``ceph`` so that
    the CLI authenticates with the dedicated keyring.
    """
    argv = shlex.split(prefix) if prefix else []
    args_list = list(args)

    if ceph_user and args_list and args_list[0] == "ceph":
        # Insert --name right after "ceph"
        args_list[1:1] = ["--name", ceph_user]

    argv.extend(args_list)
    return argv


def validate_name(name: str) -> str:
    """Validate a ceph daemon/entity/config-key name.

    Accepts alphanumerics, dots, hyphens, and underscores — the characters
    that appear in ceph mon names (``mon.a``), config keys
    (``osd_pool_default_size``), and entity names.

    Raises :class:`ValueError` if the name is empty or contains unexpected
    characters (prevents shell metacharacter injection when the name is later
    interpolated into an argument like ``mon.{name}``).
    """
    if not name or not _SAFE_NAME_RE.match(name):
        raise ValueError(f"Invalid name: {name!r}")
    return name
