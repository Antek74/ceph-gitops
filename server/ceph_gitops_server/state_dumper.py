"""State dump processor: writes agent-provided state data to the git repo."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import yaml

from ._validation import validate_section_name
from .config import StateDumpConfig
from .constants import CLUSTER_STATE_DIR, OVERRIDES_DIR, PER_DAEMON_DIR, SECTION_FILE_MAP
from .git_manager import GitManager

logger = logging.getLogger(__name__)


def _write_if_changed(filepath: Path, new_content: str) -> bool:
    """Write file only if its content differs. Returns True if written."""
    if filepath.exists():
        existing = filepath.read_text()
        if existing == new_content:
            return False
    filepath.parent.mkdir(parents=True, exist_ok=True)
    filepath.write_text(new_content)
    return True


class StateDumper:
    """Processes state dumps received from agents and commits changes to git.

    The agent runs ceph commands locally and sends JSON output to the server.
    This class writes the data to state files, sanitizes volatile fields,
    and only commits when actual configuration changes are detected.
    """

    def __init__(self, config: StateDumpConfig, git_manager: GitManager) -> None:
        self._config = config
        self._git = git_manager

    def write_and_commit(self, data: dict[str, str]) -> bool:
        """Write state data to files and commit if changed.

        Returns True if a commit was created (i.e., state actually changed).
        """
        if not self._config.enabled:
            logger.debug("State dump is disabled")
            return False

        self._write_state_files(data)

        message = (
            f"cluster(state): periodic state dump\n\n"
            f"Timestamp: {datetime.now(timezone.utc).isoformat()}\n"
            f"Source: state_dump"
        )
        sha = self._git.commit_if_changed(message)
        if sha:
            logger.info("State dump committed")
            return True
        logger.info("State dump: no changes detected, skipping commit")
        return False

    def _write_state_files(self, results: dict[str, str]) -> None:
        """Write state dump results to the git repository."""
        repo_path = self._git.repo_path

        if "config_dump" in results:
            try:
                config_data = json.loads(results["config_dump"])
                self._write_config_files(config_data, repo_path)
            except json.JSONDecodeError:
                logger.warning("Failed to parse config dump JSON")

        if "osd_pool_ls_detail" in results:
            try:
                pools_data = json.loads(results["osd_pool_ls_detail"])
                sanitized = self._sanitize_pool_data(pools_data)
                content = yaml.dump({"pools": sanitized}, default_flow_style=False)
                _write_if_changed(repo_path / CLUSTER_STATE_DIR / "pools.yml", content)
            except json.JSONDecodeError:
                logger.warning("Failed to parse pool list JSON")

        if "osd_crush_dump" in results:
            try:
                crush_data = json.loads(results["osd_crush_dump"])
                content = yaml.dump({"crush_map": crush_data}, default_flow_style=False)
                _write_if_changed(repo_path / CLUSTER_STATE_DIR / "crush_map.yml", content)
            except json.JSONDecodeError:
                logger.warning("Failed to parse CRUSH dump JSON")

        if "auth_ls" in results:
            try:
                auth_data = json.loads(results["auth_ls"])
                sanitized = []
                if isinstance(auth_data, dict) and "auth_dump" in auth_data:
                    auth_data = auth_data["auth_dump"]
                if isinstance(auth_data, list):
                    for entry in auth_data:
                        sanitized.append({
                            "entity": entry.get("entity", ""),
                            "caps": entry.get("caps", {}),
                        })
                content = yaml.dump({"entities": sanitized}, default_flow_style=False)
                _write_if_changed(repo_path / CLUSTER_STATE_DIR / "auth.yml", content)
            except json.JSONDecodeError:
                logger.warning("Failed to parse auth list JSON")

        if "status" in results:
            try:
                status_data = json.loads(results["status"])
                info = self._sanitize_status_data(status_data)
                content = yaml.dump(info, default_flow_style=False)
                _write_if_changed(repo_path / CLUSTER_STATE_DIR / "cluster_info.yml", content)
            except json.JSONDecodeError:
                logger.warning("Failed to parse status JSON")

    def _sanitize_pool_data(self, pools_data: list) -> list:
        """Strip volatile runtime counters from pool data, keeping full baseline.

        Keeps all config-level fields so defaults are tracked across Ceph releases.
        Only removes fields that change on every OSD map epoch without user action.
        """
        volatile_keys = {
            "last_change",
            "last_force_op_resend",
            "last_force_op_resend_preluminous",
            "last_force_op_resend_prenautilus",
            "snap_epoch",
            "snap_seq",
            "read_balance",
            "last_pg_merge_meta",
            "removed_snaps",
        }
        sanitized = []
        if isinstance(pools_data, list):
            for pool in pools_data:
                if isinstance(pool, dict):
                    sanitized.append({k: v for k, v in pool.items() if k not in volatile_keys})
        return sanitized

    def _sanitize_status_data(self, status_data: dict) -> dict:
        """Strip volatile fields from cluster status."""
        info: dict = {
            "fsid": status_data.get("fsid", ""),
        }
        health = status_data.get("health", {})
        if isinstance(health, dict):
            info["health"] = health.get("status", "")
        return info

    def _write_config_files(self, config_data: list[dict], repo_path) -> None:
        """Write config dump data to per-section YAML files."""
        sections: dict[str, list[dict]] = {}
        for entry in config_data:
            section = entry.get("section", "global")
            if section not in sections:
                sections[section] = []
            sections[section].append({
                "name": entry.get("name", ""),
                "value": entry.get("value", ""),
                "level": entry.get("level", ""),
                "mask": entry.get("mask", ""),
            })

        for section, entries in sections.items():
            if not validate_section_name(section):
                logger.warning("Rejecting invalid section name in config dump: %r", section)
                continue
            entries.sort(key=lambda e: e["name"])
            if "." in section and section.split(".")[0] in SECTION_FILE_MAP:
                filepath = repo_path / PER_DAEMON_DIR / f"{section}.yml"
            elif section in SECTION_FILE_MAP:
                filepath = repo_path / SECTION_FILE_MAP[section]
            else:
                filepath = repo_path / OVERRIDES_DIR / f"{section}.yml"

            content = yaml.dump(
                {"section": section, "config": entries},
                default_flow_style=False,
                sort_keys=False,
            )
            _write_if_changed(filepath, content)

        # Clean stale config files for sections no longer in the dump
        for scan_dir in [repo_path / OVERRIDES_DIR, repo_path / PER_DAEMON_DIR]:
            if not scan_dir.exists():
                continue
            for yml_file in scan_dir.glob("*.yml"):
                section_name = yml_file.stem
                if section_name in sections:
                    continue
                # In overrides/, only touch known section files (skip all.yml etc.)
                if scan_dir == repo_path / OVERRIDES_DIR and section_name not in SECTION_FILE_MAP:
                    continue
                empty = yaml.dump(
                    {"section": section_name, "config": []},
                    default_flow_style=False,
                    sort_keys=False,
                )
                _write_if_changed(yml_file, empty)

