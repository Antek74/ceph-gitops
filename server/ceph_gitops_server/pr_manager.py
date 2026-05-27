"""PR creation and management logic."""

from __future__ import annotations

import logging
import re
from collections import OrderedDict
from typing import TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    from datetime import datetime

from .models import PRInfo

from .config import PRConfig
from .constants import CLUSTER_STATE_DIR, COMMAND_TYPE_MAP, OVERRIDES_DIR
from .git_manager import GitManager
from .pr_backends import create_pr_backend
from .pr_backends.base import BasePRBackend

logger = logging.getLogger(__name__)


class PRManager:
    """Manages the creation of pull requests."""

    def __init__(self, pr_config: PRConfig, git_manager: GitManager) -> None:
        self._config = pr_config
        self._git = git_manager
        self._backend: BasePRBackend | None = None

    def _get_backend(self) -> BasePRBackend:
        """Lazily create the PR backend."""
        if self._backend is None:
            backend_type = self._config.backend
            kwargs: dict = {}

            if backend_type == "github":
                kwargs = {
                    "token": self._config.github.token,
                    "repo": self._config.github.repo,
                    "base_branch": self._config.github.base_branch,
                }
            elif backend_type == "gitlab":
                kwargs = {
                    "token": self._config.gitlab.token,
                    "url": self._config.gitlab.url,
                    "project_id": self._config.gitlab.project_id,
                    "base_branch": self._config.gitlab.base_branch,
                }
            elif backend_type == "gitea":
                kwargs = {
                    "token": self._config.gitea.token,
                    "url": self._config.gitea.url,
                    "repo": self._config.gitea.repo,
                    "base_branch": self._config.gitea.base_branch,
                }

            self._backend = create_pr_backend(backend_type, **kwargs)

        return self._backend

    async def create_pr(self) -> PRInfo | None:
        """Create or update the PR for pending changes.

        Returns PRInfo if a PR was created, None if no changes to PR.
        """
        from .constants import PENDING_BRANCH

        branch_name = PENDING_BRANCH
        self._git.ensure_pending_branch(sync=True)

        # Sync config/pool state BEFORE checking for commits.
        # If the agent was offline when a change was made, the state dump on
        # agent restart updates the state branch but produces no audit event.
        # Without this early sync, pending would have no commits and we'd
        # return early below, leaving pending's overrides/ stale. Running
        # sync first lets commit_if_changed turn the drift into a pending
        # commit, which then flows through the normal PR pipeline.
        self._sync_state_to_pending()

        commits = self._git.get_pending_branch_commits()

        if not commits:
            logger.info("No commits on %s, skipping PR creation", branch_name)
            return None

        # Generate deduplicated changes script on the pending branch
        self._write_changes_script(commits)

        # Generate overrides.yml (all config values differing from defaults)
        self._write_overrides_file()

        # Push the pending branch to remote
        if not self._git.push(branch_name):
            raise RuntimeError(f"Failed to push branch {branch_name} to remote")

        # Build PR title and body
        title = "Ceph config changes (pending review)"
        body = self._build_pr_body(commits)

        # Create the PR
        backend = self._get_backend()
        pr_info = await backend.create_pr(
            title=title,
            body=body,
            head_branch=branch_name,
        )
        pr_info.total_commits = len(commits)

        logger.info(
            "PR ready: %s (%d commits)",
            pr_info.url,
            len(commits),
        )
        return pr_info

    _CONFIG_SET_RE = re.compile(r"^ceph config set (\S+) (\S+) (.+)$")
    _CONFIG_RM_RE = re.compile(r"^ceph config rm (\S+) (\S+)")
    _POOL_CREATE_RE = re.compile(r"^ceph osd pool create (\S+)")
    _POOL_RM_RE = re.compile(r"^ceph osd pool (?:rm|delete) (\S+)")
    _POOL_SET_RE = re.compile(r"^ceph osd pool set (\S+) (\S+) (.+)$")

    def _load_branch_config(self, branch_name: str) -> dict[tuple[str, str], str]:
        """Load config (section, key) -> value from a branch's overrides/ YAML files."""
        config_map: dict[tuple[str, str], str] = {}
        try:
            branch_commit = self._git.repo.heads[branch_name].commit
        except (IndexError, ValueError):
            return config_map

        for blob in branch_commit.tree.traverse():
            if blob.type != "blob":
                continue
            if not blob.path.startswith(f"{OVERRIDES_DIR}/") or not blob.path.endswith(".yml"):
                continue
            if blob.path == f"{OVERRIDES_DIR}/all.yml":
                continue
            try:
                data = yaml.safe_load(blob.data_stream.read().decode())
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            section = data.get("section", "")
            for entry in data.get("config", []):
                name = entry.get("name", "")
                value = str(entry.get("value", ""))
                if section and name:
                    config_map[(section, name)] = value
        return config_map

    def _sync_state_to_pending(self) -> None:
        """Copy overrides/ and cluster_state/ from state branch to pending branch.

        This ensures the PR includes config/state file diffs and, once merged,
        populates main with real data so the no-op filter works.
        """
        branches = [b.name for b in self._git.repo.branches]
        if "state" not in branches:
            return

        state_commit = self._git.repo.heads["state"].commit

        for blob in state_commit.tree.traverse():
            if blob.type != "blob":
                continue
            if not (blob.path.startswith(f"{OVERRIDES_DIR}/")
                    or blob.path.startswith(f"{CLUSTER_STATE_DIR}/")):
                continue
            dest = self._git.repo_path / blob.path
            # A previous buggy run may have written a git tree object
            # as a flat file; remove it so mkdir can create the directory.
            for parent in reversed(dest.parent.parents):
                if parent == self._git.repo_path:
                    continue
                if parent.is_file():
                    parent.unlink()
            if dest.parent.is_file():
                dest.parent.unlink()
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(blob.data_stream.read())

        sha = self._git.commit_if_changed(
            "chore: sync config state",
            paths=[f"{OVERRIDES_DIR}/", f"{CLUSTER_STATE_DIR}/"],
        )
        if sha:
            logger.info("Synced config state from state branch")

    def _load_branch_pool_names(self, branch_name: str) -> set[str]:
        """Load pool names from a branch's pools.yml."""
        pool_names: set[str] = set()
        try:
            branch_commit = self._git.repo.heads[branch_name].commit
            blob = branch_commit.tree / CLUSTER_STATE_DIR / "pools.yml"
            data = yaml.safe_load(blob.data_stream.read().decode())
        except (IndexError, ValueError, KeyError, Exception):
            return pool_names
        if isinstance(data, dict):
            for pool in data.get("pools", []):
                if isinstance(pool, dict) and "pool_name" in pool:
                    pool_names.add(pool["pool_name"])
        return pool_names

    def _write_changes_script(self, commits: list) -> None:
        """Generate a deduplicated changes.sh from audit-event commit messages."""
        # Ensure we're on the pending branch
        self._git.ensure_pending_branch()

        # Extract commands from commits (oldest first)
        config_cmds: OrderedDict[tuple[str, str], str] = OrderedDict()
        # Tracks the commit time of the latest config_set per key. Used below
        # to decide event-vs-state authority by timestamp, so we only drop
        # events that provably predate the state branch HEAD.
        config_cmd_times: dict[tuple[str, str], datetime] = {}
        pool_lifecycle: dict[str, str | None] = {}
        pool_settings: OrderedDict[tuple[str, str], str] = OrderedDict()
        other_cmds: OrderedDict[str, str] = OrderedDict()

        for commit in reversed(commits):
            # Extract Command: line from commit body
            cmd = None
            for line in commit.message.split("\n"):
                if line.startswith("Command: "):
                    cmd = line[len("Command: "):].strip()
                    break
            if not cmd:
                continue

            # Defense-in-depth: re-validate against the current write-command
            # allowlist. Filters out historical commits created by older server
            # versions whose allowlist was looser (e.g. bare 'osd blocklist'
            # matching 'osd blocklist ls'). Mirrors api/events.py:86-87 so the
            # ingest-time and PR-time checks stay in lockstep.
            cmd_body = cmd.removeprefix("ceph").strip()
            if not any(cmd_body.startswith(prefix) for prefix in COMMAND_TYPE_MAP):
                continue

            m_set = self._CONFIG_SET_RE.match(cmd)
            m_rm = self._CONFIG_RM_RE.match(cmd)
            m_pool_create = self._POOL_CREATE_RE.match(cmd)
            m_pool_rm = self._POOL_RM_RE.match(cmd)
            m_pool_set = self._POOL_SET_RE.match(cmd)
            if m_set:
                key = (m_set.group(1), m_set.group(2))
                config_cmds[key] = cmd
                config_cmd_times[key] = commit.committed_datetime
            elif m_rm:
                key = (m_rm.group(1), m_rm.group(2))
                config_cmds.pop(key, None)
                config_cmd_times.pop(key, None)
            elif m_pool_create:
                pool_name = m_pool_create.group(1)
                pool_lifecycle[pool_name] = cmd
            elif m_pool_rm:
                pool_name = m_pool_rm.group(1)
                existing = pool_lifecycle.get(pool_name)
                if existing is not None and self._POOL_CREATE_RE.match(existing):
                    # create + rm = no-op
                    pool_lifecycle[pool_name] = None
                elif existing is None and pool_name in pool_lifecycle:
                    # already marked as no-op, stay None
                    pass
                else:
                    # pool existed before today — last rm wins
                    pool_lifecycle[pool_name] = cmd
            elif m_pool_set:
                key = (m_pool_set.group(1), m_pool_set.group(2))
                pool_settings[key] = cmd
            else:
                other_cmds[cmd] = cmd

        # Load baseline configs for net-change comparison
        main_branch = self._git.get_main_branch()
        main_config = self._load_branch_config(main_branch.name)

        defaults_config: dict[tuple[str, str], str] = {}
        if "defaults" in [b.name for b in self._git.repo.branches]:
            defaults_config = self._load_branch_config("defaults")

        # Load state branch once; reused by the command-filter loop and the
        # drift section below. Authority between an event and the state
        # branch is decided by timestamp, not value equality — see the
        # filter loop below.
        state_config: dict[tuple[str, str], str] = {}
        state_head_ts: datetime | None = None
        if "state" in [b.name for b in self._git.repo.branches]:
            state_config = self._load_branch_config("state")
            state_head_ts = self._git.repo.heads["state"].commit.committed_datetime

        # Filter out no-op and superseded commands:
        #   - value matches main                                   (already approved)
        #   - value matches Ceph default and key absent from main  (reverted)
        #   - event predates state AND disagrees with it           (superseded
        #       by a later change the agent didn't witness — offline /
        #       restart / dropped event). If the event is newer than the
        #       state dump, the event IS the authoritative observation
        #       and must be kept regardless of disagreement.
        filtered_config: OrderedDict[tuple[str, str], str] = OrderedDict()
        for key, cmd in config_cmds.items():
            m = self._CONFIG_SET_RE.match(cmd)
            if m:
                value = m.group(3)
                if main_config.get(key) == value:
                    continue
                if key not in main_config and defaults_config.get(key) == value:
                    continue
                event_ts = config_cmd_times.get(key)
                if (
                    key in state_config
                    and state_config[key] != value
                    and state_head_ts is not None
                    and event_ts is not None
                    and event_ts <= state_head_ts
                ):
                    continue
            filtered_config[key] = cmd
        config_cmds = filtered_config

        # Filter pool lifecycle against main's pools.yml
        main_pool_names = self._load_branch_pool_names(main_branch.name)

        filtered_pool_cmds: list[str] = []
        for pool_name, cmd in pool_lifecycle.items():
            if cmd is None:
                continue  # create + rm = no-op
            if self._POOL_CREATE_RE.match(cmd) and pool_name in main_pool_names:
                continue  # creating a pool that already exists = no-op
            filtered_pool_cmds.append(cmd)

        # Drop pool settings for pools that were created+removed today
        filtered_pool_settings: list[str] = []
        for (pool_name, _prop), cmd in pool_settings.items():
            if pool_lifecycle.get(pool_name) is None and pool_name not in main_pool_names:
                continue  # pool was created and removed today
            filtered_pool_settings.append(cmd)

        # Derive date header from oldest commit
        if commits:
            oldest = commits[-1].committed_datetime.date().isoformat()
            date_header = f"# Net changes since {oldest}"
        else:
            date_header = "# Net changes"

        # Build log file
        lines = [
            date_header,
            "# Auto-generated from audit-event commits — last state of each key wins.",
            "# This file resets with each merged PR — it only reflects",
            "# commands observed since the last approval.",
            "# It may be INCOMPLETE if the agent was offline.",
            "# For the full config state, see overrides/all.yml.",
            "",
        ]

        # Config commands sorted by (section, name)
        sorted_config = sorted(config_cmds.items(), key=lambda kv: kv[0])
        for _key, cmd in sorted_config:
            lines.append(cmd)

        # Pool commands
        pool_cmds = filtered_pool_cmds + filtered_pool_settings
        if sorted_config and pool_cmds:
            lines.append("")
        for cmd in pool_cmds:
            lines.append(cmd)

        # Remaining non-config, non-pool commands
        has_prior = bool(sorted_config or pool_cmds)
        if has_prior and other_cmds:
            lines.append("")
        for cmd in other_cmds.values():
            lines.append(cmd)

        # Config drift: values in state but not approved on main and not
        # already covered by an event-based command above. state_config
        # was loaded above and reused here.
        drift_lines: list[str] = []
        for (section, name), value in sorted(state_config.items()):
            key = (section, name)
            if key in config_cmds:
                continue
            if main_config.get(key) == value:
                continue
            if key not in main_config and defaults_config.get(key) == value:
                continue
            drift_lines.append(f"# {section}.{name} = {value}")

        # Always render the drift header so reviewers know the section was
        # considered. An explicit "(none)" body removes the ambiguity of
        # "is there no drift, or did the check not run?"
        has_any = bool(sorted_config or pool_cmds or other_cmds)
        if has_any:
            lines.append("")
        lines.append("# --- Config drift (not captured by agent) ---")
        if drift_lines:
            lines.extend(drift_lines)
        else:
            lines.append(
                "# (no drift detected: state branch matches main "
                "for all non-default values)"
            )

        lines.append("")

        log_path = self._git.repo_path / "last_agent_audit.log"
        log_path.write_text("\n".join(lines))

        # Stage and commit if changed
        sha = self._git.commit_if_changed(
            "chore: update last_agent_audit.log", paths="last_agent_audit.log"
        )
        if sha:
            logger.info("Committed last_agent_audit.log")

    def _write_overrides_file(self) -> None:
        """Generate overrides/all.yml listing all config values that differ from defaults."""
        self._git.ensure_pending_branch()

        state_config: dict[tuple[str, str], str] = {}
        if "state" in [b.name for b in self._git.repo.branches]:
            state_config = self._load_branch_config("state")

        defaults_config: dict[tuple[str, str], str] = {}
        if "defaults" in [b.name for b in self._git.repo.branches]:
            defaults_config = self._load_branch_config("defaults")

        # Collect overrides: state values that differ from defaults
        overrides: dict[str, list[dict[str, str]]] = {}
        for (section, name), value in sorted(state_config.items()):
            if defaults_config.get((section, name)) == value:
                continue
            overrides.setdefault(section, []).append({"name": name, "value": value})

        data = {"overrides": overrides} if overrides else {"overrides": {}}
        path = self._git.repo_path / OVERRIDES_DIR / "all.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.dump(data, default_flow_style=False, sort_keys=True))

        sha = self._git.commit_if_changed(
            "chore: update overrides/all.yml", paths=f"{OVERRIDES_DIR}/all.yml"
        )
        if sha:
            logger.info("Committed overrides/all.yml")

    def _build_pr_body(self, commits: list) -> str:
        """Build a markdown PR body from pending commits."""
        if commits:
            oldest = commits[-1].committed_datetime.date().isoformat()
            newest = commits[0].committed_datetime.date().isoformat()
            date_range = oldest if oldest == newest else f"{oldest} to {newest}"
        else:
            date_range = "pending"

        lines = [
            f"## Ceph Configuration Changes — {date_range}",
            "",
            f"**Total changes:** {len(commits)}",
            "",
            "### Changes",
            "",
        ]

        for commit in reversed(commits):  # Oldest first
            # Extract first line of commit message
            summary = commit.message.split("\n")[0]
            sha_short = commit.hexsha[:8]
            lines.append(f"- `{sha_short}` {summary}")

        lines.extend([
            "",
            "---",
            "*Generated by ceph-gitops*",
        ])

        return "\n".join(lines)

    async def close(self) -> None:
        """Close the PR backend client."""
        if self._backend:
            await self._backend.close()
