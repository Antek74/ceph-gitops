"""Tests for PRManager changes.sh generation and net-change filtering."""

import tempfile
from datetime import datetime, timezone

import git
import pytest
import yaml

from ceph_gitops_server.config import PRConfig, GitHubPRConfig
from ceph_gitops_server.git_manager import GitManager
from ceph_gitops_server.models import CephEvent
from ceph_gitops_server.pr_manager import PRManager

def _make_event(command: str, **kwargs) -> CephEvent:
    defaults = {
        "cluster_name": "test-cluster",
        "cluster_fsid": "test-fsid",
        "timestamp": datetime(2026, 2, 10, 14, 0, 0, tzinfo=timezone.utc),
        "entity": "client.admin",
        "command": command,
        "event_type": "config",
        "scope": "mon",
        "description": command,
        "source": "audit_channel",
    }
    defaults.update(kwargs)
    return CephEvent(**defaults)


def _write_config_yml(gm: GitManager, section: str, entries: list[dict]) -> None:
    """Write a config YAML file on the current branch."""
    path = gm.repo_path / "overrides" / f"{section}.yml"
    data = {"section": section, "config": entries}
    path.write_text(yaml.dump(data, default_flow_style=False))
    gm.repo.git.add(str(path))


def _write_pools_yml(gm: GitManager, pool_names: list[str]) -> None:
    """Write pools.yml on the current branch with given pool names."""
    pools = [{"pool_name": name, "pool_id": i, "size": 3} for i, name in enumerate(pool_names)]
    path = gm.repo_path / "cluster_state" / "pools.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.dump({"pools": pools}, default_flow_style=False))
    gm.repo.git.add(str(path))


def _setup_main_branch(gm: GitManager) -> None:
    """Set up main branch with one override and pools."""
    _write_config_yml(gm, "mon", [
        {"name": "auth_allow_insecure_global_id_reclaim", "value": "false",
         "level": "advanced", "mask": ""},
    ])
    _write_pools_yml(gm, ["rbd", "cephfs_data", "cephfs_metadata"])
    gm.repo.index.commit(
        "setup main config",
        author=git.Actor("test", "test@test.com"),
        committer=git.Actor("test", "test@test.com"),
    )


def _setup_defaults_branch(gm: GitManager) -> None:
    """Create defaults branch with Ceph defaults for mon section."""
    gm.repo.create_head("defaults", gm.get_main_branch().commit)
    gm.repo.heads["defaults"].checkout()
    _write_config_yml(gm, "mon", [
        {"name": "auth_allow_insecure_global_id_reclaim", "value": "true",
         "level": "advanced", "mask": ""},
        {"name": "rbd_tracing", "value": "false",
         "level": "advanced", "mask": ""},
    ])
    gm.repo.index.commit(
        "setup defaults config",
        author=git.Actor("test", "test@test.com"),
        committer=git.Actor("test", "test@test.com"),
    )
    gm.get_main_branch().checkout()


@pytest.fixture
def pr_env():
    """Set up a temp git repo with main + defaults branches and a PRManager."""
    with tempfile.TemporaryDirectory() as d:
        gm = GitManager(repo_path=d, author_name="test", author_email="test@test.com")
        gm.init_repo()
        _setup_main_branch(gm)
        _setup_defaults_branch(gm)
        pm = PRManager(PRConfig(github=GitHubPRConfig(token="test", repo="t/t")), gm)
        yield gm, pm


@pytest.fixture
def pr_env_no_defaults():
    """Same as pr_env but without a defaults branch."""
    with tempfile.TemporaryDirectory() as d:
        gm = GitManager(repo_path=d, author_name="test", author_email="test@test.com")
        gm.init_repo()
        _setup_main_branch(gm)
        pm = PRManager(PRConfig(github=GitHubPRConfig(token="test", repo="t/t")), gm)
        yield gm, pm


def _commit_events(gm: GitManager, commands: list[str]) -> list:
    """Create event commits on the pending branch and return the commit list."""
    gm.ensure_pending_branch()
    for cmd in commands:
        gm.commit_event(_make_event(cmd))
    return gm.get_pending_branch_commits()


def _read_audit_log(gm: GitManager) -> str:
    return (gm.repo_path / "last_agent_audit.log").read_text()


def test_changes_sh_basic(pr_env):
    """A genuine new config setting appears in changes.sh."""
    gm, pm = pr_env
    commits = _commit_events(gm, ["ceph config set mon rgw_enable_static_website true"])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "ceph config set mon rgw_enable_static_website true" in content


def test_changes_sh_filters_default_revert(pr_env):
    """Setting a value to its default (not in main) is filtered out."""
    gm, pm = pr_env
    commits = _commit_events(gm, [
        "ceph config set mon rbd_tracing true",
        "ceph config set mon rbd_tracing false",  # reverts to default
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "rbd_tracing" not in content


def test_changes_sh_filters_match_main(pr_env):
    """Setting a value that already matches main is filtered out."""
    gm, pm = pr_env
    commits = _commit_events(gm, [
        "ceph config set mon auth_allow_insecure_global_id_reclaim false",
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "auth_allow_insecure_global_id_reclaim" not in content


def test_changes_sh_keeps_override_over_main(pr_env):
    """Setting a value that differs from main is kept."""
    gm, pm = pr_env
    commits = _commit_events(gm, [
        "ceph config set mon auth_allow_insecure_global_id_reclaim true",
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "ceph config set mon auth_allow_insecure_global_id_reclaim true" in content


def test_changes_sh_config_rm_not_in_main(pr_env):
    """config set then config rm for a key not in main leaves nothing."""
    gm, pm = pr_env
    commits = _commit_events(gm, [
        "ceph config set mon foo bar",
        "ceph config rm mon foo",
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "foo" not in content


def test_changes_sh_no_defaults_branch(pr_env_no_defaults):
    """Without a defaults branch, filtering still works (main comparison only)."""
    gm, pm = pr_env_no_defaults
    commits = _commit_events(gm, [
        # This would be filtered by defaults, but no defaults branch exists
        "ceph config set mon rbd_tracing false",
        # This matches main — should still be filtered
        "ceph config set mon auth_allow_insecure_global_id_reclaim false",
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    # rbd_tracing stays because no defaults branch to compare against
    assert "rbd_tracing" in content
    # auth_allow_insecure_global_id_reclaim filtered because it matches main
    assert "auth_allow_insecure_global_id_reclaim" not in content


# --- Pool semantic dedup tests ---


def test_pool_create_rm_noop(pr_env):
    """Pool create + rm for a pool not on main is a no-op."""
    gm, pm = pr_env
    commits = _commit_events(gm, [
        "ceph osd pool create tmp",
        "ceph osd pool rm tmp tmp --yes-i-really-really-mean-it",
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "tmp" not in content


def test_pool_create_rm_with_failed_rm(pr_env):
    """Create + failed rm + successful rm = all removed."""
    gm, pm = pr_env
    commits = _commit_events(gm, [
        "ceph osd pool create tmp",
        "ceph osd pool rm tmp",  # failed (missing pool2)
        "ceph osd pool rm tmp tmp --yes-i-really-really-mean-it",  # succeeded
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "tmp" not in content


def test_pool_rm_existing(pr_env):
    """Removing a pool that exists on main is a real change."""
    gm, pm = pr_env
    commits = _commit_events(gm, [
        "ceph osd pool rm rbd rbd --yes-i-really-really-mean-it",
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "ceph osd pool rm rbd rbd --yes-i-really-really-mean-it" in content


def test_pool_create_existing(pr_env):
    """Creating a pool that already exists on main is a no-op."""
    gm, pm = pr_env
    commits = _commit_events(gm, [
        "ceph osd pool create rbd",
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "pool create" not in content


def test_pool_set_last_write_wins(pr_env):
    """Multiple pool set for same property keeps last value."""
    gm, pm = pr_env
    commits = _commit_events(gm, [
        "ceph osd pool set rbd size 3",
        "ceph osd pool set rbd size 5",
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "size 3" not in content
    assert "ceph osd pool set rbd size 5" in content


def test_pool_set_for_removed_pool(pr_env):
    """Pool settings for a pool that was created+removed are dropped."""
    gm, pm = pr_env
    commits = _commit_events(gm, [
        "ceph osd pool create tmp",
        "ceph osd pool set tmp size 5",
        "ceph osd pool rm tmp tmp --yes-i-really-really-mean-it",
    ])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "tmp" not in content


# --- State sync and changes.sh filter tests ---


def _actor():
    return git.Actor("test", "test@test.com")


def test_sync_state_to_pending(pr_env):
    """Config files from state branch appear on pending after sync."""
    gm, pm = pr_env
    # Create state branch with config data
    gm.repo.create_head("state", gm.get_main_branch().commit)
    gm.repo.heads["state"].checkout()
    _write_config_yml(gm, "osd", [
        {"name": "osd_max_backfills", "value": "2", "level": "advanced", "mask": ""},
    ])
    gm.repo.index.commit("state: config dump", author=_actor(), committer=_actor())

    # Switch to pending and sync
    gm.ensure_pending_branch()
    pm._sync_state_to_pending()

    # Verify osd config file now exists on pending
    osd_yml = gm.repo_path / "overrides" / "osd.yml"
    data = yaml.safe_load(osd_yml.read_text())
    assert data["section"] == "osd"
    assert data["config"][0]["name"] == "osd_max_backfills"


def test_sync_state_no_state_branch(pr_env):
    """Sync is a no-op when no state branch exists."""
    gm, pm = pr_env
    gm.ensure_pending_branch()
    # Should not raise
    pm._sync_state_to_pending()


def test_state_drift_produces_pending_commit_without_events(pr_env):
    """Regression: agent-offline config change must still surface as a PR.

    Scenario: agent is stopped, operator runs `ceph config set ...`, agent is
    restarted. The startup state-dump writes the new value to the `state`
    branch but no audit event is sent (the change happened while the watcher
    was down). Pending therefore has zero event commits.

    Before the fix, `create_pr()` called `get_pending_branch_commits()` and
    returned early on the empty list, so `_sync_state_to_pending()` never ran
    and the change never reached the PR. The fix moves the sync before the
    commits check, so state drift turns into a `chore: sync config state`
    commit on pending, which flows through the normal PR pipeline.
    """
    gm, pm = pr_env

    # Simulate the agent's startup state-dump updating the state branch.
    gm.repo.create_head("state", gm.get_main_branch().commit)
    gm.repo.heads["state"].checkout()
    _write_config_yml(gm, "osd", [
        {"name": "osd_max_backfills", "value": "4", "level": "advanced", "mask": ""},
    ])
    gm.repo.index.commit("state: dump", author=_actor(), committer=_actor())

    # Pending exists but carries NO event commits — agent saw nothing.
    gm.ensure_pending_branch()
    assert gm.get_pending_branch_commits() == []

    # Sync alone must turn the drift into a pending commit.
    pm._sync_state_to_pending()

    commits = gm.get_pending_branch_commits()
    assert len(commits) == 1
    assert "sync config state" in commits[0].message

    # And the new override file must be present on pending.
    osd_yml = gm.repo_path / "overrides" / "osd.yml"
    data = yaml.safe_load(osd_yml.read_text())
    assert data["config"][0]["value"] == "4"


def test_filter_works_after_merge_with_state_sync(pr_env):
    """After a PR with state sync is merged, the next PR filters via config YAML."""
    gm, pm = pr_env

    # Create state branch with a config value
    gm.repo.create_head("state", gm.get_main_branch().commit)
    gm.repo.heads["state"].checkout()
    _write_config_yml(gm, "mon", [
        {"name": "debug_mon", "value": "2/5", "level": "advanced", "mask": ""},
        {"name": "auth_allow_insecure_global_id_reclaim", "value": "false",
         "level": "advanced", "mask": ""},
    ])
    gm.repo.index.commit("state: dump", author=_actor(), committer=_actor())

    # First PR cycle: sync state to pending, then generate changes.sh
    gm.ensure_pending_branch()
    commits = _commit_events(gm, ["ceph config set mon debug_mon 2/5"])
    pm._sync_state_to_pending()
    pm._write_changes_script(commits)

    # Simulate merge: fast-forward main to pending
    from ceph_gitops_server.constants import PENDING_BRANCH
    main = gm.get_main_branch()
    main.set_commit(gm.repo.heads[PENDING_BRANCH].commit)
    main.checkout()
    gm.repo.delete_head(PENDING_BRANCH, force=True)

    # Second PR cycle: same command should be filtered by main's config YAML
    commits2 = _commit_events(gm, ["ceph config set mon debug_mon 2/5"])
    pm._write_changes_script(commits2)

    content = _read_audit_log(gm)
    assert "debug_mon" not in content


# --- Config drift tests ---


def _make_pending_commit(gm):
    """Create a dummy commit on the pending branch (no Command: line)."""
    gm.ensure_pending_branch()
    dummy = gm.repo_path / ".pending-marker"
    dummy.write_text("pending")
    gm.repo.index.add([str(dummy)])
    commit = gm.repo.index.commit(
        "chore: pending marker", author=_actor(), committer=_actor()
    )
    return [commit]


def test_changes_sh_includes_state_drift(pr_env):
    """Config values in state but not in main appear as drift comments."""
    gm, pm = pr_env
    gm.repo.create_head("state", gm.get_main_branch().commit)
    gm.repo.heads["state"].checkout()
    _write_config_yml(gm, "osd", [
        {"name": "osd_max_backfills", "value": "2", "level": "advanced", "mask": ""},
    ])
    gm.repo.index.commit("state: dump", author=_actor(), committer=_actor())

    commits = _make_pending_commit(gm)
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "# osd.osd_max_backfills = 2" in content
    assert "Config drift" in content


def test_changes_sh_drift_filtered_by_main(pr_env):
    """State-derived drift matching main's config is excluded."""
    gm, pm = pr_env
    # State has the same value as main already has
    gm.repo.create_head("state", gm.get_main_branch().commit)
    gm.repo.heads["state"].checkout()
    _write_config_yml(gm, "mon", [
        {"name": "auth_allow_insecure_global_id_reclaim", "value": "false",
         "level": "advanced", "mask": ""},
    ])
    gm.repo.index.commit("state: dump", author=_actor(), committer=_actor())

    commits = _make_pending_commit(gm)
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    # Value matches main — should NOT appear in drift
    assert "auth_allow_insecure_global_id_reclaim" not in content


def test_stale_config_cmd_superseded_by_state(pr_env):
    """A config_set event that is OLDER than the state branch HEAD and whose
    value disagrees with state must be dropped, and the current state value
    must appear in the drift section.

    Regression for the agent-offline scenario where an older event (value=3)
    was masking a newer state value (value=4) because the filter matched on
    key alone without comparing values.
    """
    import time

    gm, pm = pr_env

    # Pending carries a STALE event FIRST (older commit).
    commits = _commit_events(gm, ["ceph config set global mon_data_avail_crit 3"])

    # Ensure the state branch commit lands with a strictly later
    # committed_datetime than the event commit above. Git timestamps
    # are second-resolution, so sleep a bit more than one second.
    time.sleep(1.1)

    # State branch (created LATER) carries the CURRENT value (4).
    gm.repo.create_head("state", gm.get_main_branch().commit)
    gm.repo.heads["state"].checkout()
    _write_config_yml(gm, "global", [
        {"name": "mon_data_avail_crit", "value": "4",
         "level": "advanced", "mask": ""},
    ])
    gm.repo.index.commit("state: newer dump", author=_actor(), committer=_actor())

    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    # Stale command must be dropped.
    assert "mon_data_avail_crit 3" not in content
    # Current state value must surface as drift.
    assert "# global.mon_data_avail_crit = 4" in content


def test_fresh_config_cmd_newer_than_state_is_kept(pr_env):
    """A config_set event committed AFTER the state branch HEAD must NOT
    be dropped, even if its value disagrees with state.

    Regression for the agent-running scenario where an earlier iteration
    of the filter dropped fresh events on value disagreement alone, which
    hid real changes whenever the agent's state-dump cron had not yet
    re-fired.
    """
    import time

    gm, pm = pr_env

    # Older state branch carries the PREVIOUS value (4).
    gm.repo.create_head("state", gm.get_main_branch().commit)
    gm.repo.heads["state"].checkout()
    _write_config_yml(gm, "global", [
        {"name": "mon_data_avail_crit", "value": "4",
         "level": "advanced", "mask": ""},
    ])
    gm.repo.index.commit("state: older dump", author=_actor(), committer=_actor())

    # Ensure the next commit has a strictly later committed_datetime
    # than the state head above. Git timestamps are second-resolution.
    time.sleep(1.1)

    # Fresh event on pending with a NEWER value (7).
    commits = _commit_events(gm, ["ceph config set global mon_data_avail_crit 7"])
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    # Fresh event MUST appear verbatim in the audit log.
    assert "ceph config set global mon_data_avail_crit 7" in content
    # Stale state value must NOT surface as drift (the event is
    # authoritative now; the drift block defers to config_cmds).
    assert "# global.mon_data_avail_crit = 4" not in content


def test_changes_sh_drift_header_always_present_when_empty(pr_env):
    """Drift header renders even when there are no drift lines.

    Prevents the ambiguity of "did the drift check run and find nothing,
    or did it not run at all?"
    """
    gm, pm = pr_env
    # No state branch at all — drift computation has nothing to add.
    commits = _make_pending_commit(gm)
    pm._write_changes_script(commits)

    content = _read_audit_log(gm)
    assert "--- Config drift (not captured by agent) ---" in content
    assert "no drift detected" in content


# --- Overrides.yml tests ---


def _read_overrides(gm: GitManager) -> dict:
    """Read and parse overrides/all.yml from the working tree."""
    path = gm.repo_path / "overrides" / "all.yml"
    return yaml.safe_load(path.read_text())


def _create_state_branch(gm: GitManager, section: str, entries: list[dict]) -> None:
    """Create a state branch with config data."""
    gm.repo.create_head("state", gm.get_main_branch().commit)
    gm.repo.heads["state"].checkout()
    _write_config_yml(gm, section, entries)
    gm.repo.index.commit("state: config dump", author=_actor(), committer=_actor())


def test_overrides_shows_non_default_values(pr_env):
    """State values differing from defaults appear in overrides.yml."""
    gm, pm = pr_env
    _create_state_branch(gm, "osd", [
        {"name": "osd_max_backfills", "value": "2", "level": "advanced", "mask": ""},
    ])

    gm.ensure_pending_branch()
    pm._write_overrides_file()

    data = _read_overrides(gm)
    osd_entries = data["overrides"].get("osd", [])
    assert any(e["name"] == "osd_max_backfills" and e["value"] == "2" for e in osd_entries)


def test_overrides_excludes_default_values(pr_env):
    """State values matching defaults are excluded from overrides.yml."""
    gm, pm = pr_env
    _create_state_branch(gm, "mon", [
        {"name": "rbd_tracing", "value": "false", "level": "advanced", "mask": ""},
    ])

    gm.ensure_pending_branch()
    pm._write_overrides_file()

    data = _read_overrides(gm)
    mon_entries = data["overrides"].get("mon", [])
    assert not any(e["name"] == "rbd_tracing" for e in mon_entries)


def test_overrides_empty_without_state(pr_env):
    """Without a state branch, overrides.yml has empty overrides."""
    gm, pm = pr_env
    gm.ensure_pending_branch()
    pm._write_overrides_file()

    data = _read_overrides(gm)
    assert data["overrides"] == {}


def test_overrides_no_defaults_branch(pr_env_no_defaults):
    """Without defaults branch, all state values are overrides."""
    gm, pm = pr_env_no_defaults
    _create_state_branch(gm, "osd", [
        {"name": "osd_max_backfills", "value": "2", "level": "advanced", "mask": ""},
    ])

    gm.ensure_pending_branch()
    pm._write_overrides_file()

    data = _read_overrides(gm)
    osd_entries = data["overrides"].get("osd", [])
    assert any(e["name"] == "osd_max_backfills" for e in osd_entries)
