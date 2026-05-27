"""Defaults dump processor: writes Ceph default values to the git repo."""

from __future__ import annotations

import json
import logging

import yaml

from ._validation import validate_section_name
from .constants import OVERRIDES_DIR, PER_DAEMON_DIR, SECTION_FILE_MAP
from .git_manager import GitManager
from .state_dumper import _write_if_changed

logger = logging.getLogger(__name__)


def _normalize_value(val) -> str:
    """Convert ceph config help default to string matching ceph config dump format.

    ceph config help returns native types (bool, int), while ceph config dump
    returns all values as strings. Python str(True) gives "True" but ceph uses
    "true", so bools need lowercasing.
    """
    if isinstance(val, bool):
        return str(val).lower()
    return str(val)


class DefaultsDumper:
    """Processes defaults dumps from agents and commits to the defaults branch.

    Writes per-section YAML files with Ceph's built-in default values
    for every config key that has an override in ``ceph config dump``.
    """

    def __init__(self, git_manager: GitManager) -> None:
        self._git = git_manager

    def write_and_commit(self, data: dict[str, str]) -> bool:
        """Write defaults data to files and commit if changed.

        Returns True if a commit was created.
        """
        try:
            help_entries = json.loads(data.get("config_defaults", "[]"))
        except json.JSONDecodeError:
            logger.warning("Failed to parse config_defaults JSON")
            return False

        if not help_entries:
            logger.info("Defaults dump: no entries, skipping")
            return False

        # Parse ceph version
        ceph_version = ""
        try:
            ver_data = json.loads(data.get("ceph_version", "{}"))
            ceph_version = ver_data.get("version", str(ver_data))
        except json.JSONDecodeError:
            pass

        # Group entries by section
        section_entries: dict[str, list[dict]] = {}
        for entry in help_entries:
            for section in entry.get("overridden_sections", ["global"]):
                section_entries.setdefault(section, [])
                section_entries[section].append({
                    "name": entry.get("name", ""),
                    "value": _normalize_value(entry.get("default", "")),
                    "level": entry.get("level", ""),
                    "mask": "",
                })

        # Write per-section YAML files
        repo_path = self._git.repo_path
        for section, entries in section_entries.items():
            if not validate_section_name(section):
                logger.warning("Rejecting invalid section name in defaults dump: %r", section)
                continue
            # Sort entries by name for stable diffs
            entries.sort(key=lambda e: e["name"])

            if "." in section and section.split(".")[0] in SECTION_FILE_MAP:
                filepath = repo_path / PER_DAEMON_DIR / f"{section}.yml"
            elif section in SECTION_FILE_MAP:
                filepath = repo_path / SECTION_FILE_MAP[section]
            else:
                filepath = repo_path / OVERRIDES_DIR / f"{section}.yml"

            filepath.parent.mkdir(parents=True, exist_ok=True)
            content = yaml.dump(
                {
                    "section": section,
                    "config": entries,
                },
                default_flow_style=False,
                sort_keys=False,
            )
            _write_if_changed(filepath, content)

        # Build version tag for commit message
        ver_tag = ""
        if ceph_version:
            parts = ceph_version.split()
            # "ceph version 19.2.0 ..." -> extract "19.2.0"
            if len(parts) >= 3 and parts[0] == "ceph":
                ver_tag = f" (v{parts[2]})"
            else:
                ver_tag = f" ({ceph_version[:40]})"

        message = (
            f"config(defaults): Ceph default values{ver_tag}\n\n"
            f"Sections: {', '.join(sorted(section_entries.keys()))}\n"
            f"Keys: {sum(len(v) for v in section_entries.values())}"
        )
        sha = self._git.commit_if_changed(message)
        if sha:
            logger.info("Defaults committed")
            return True
        logger.info("Defaults dump: no changes detected, skipping commit")
        return False
