"""Tests for the git manager."""

import tempfile
from datetime import datetime, timezone

import git as gitmod
import pytest

from ceph_gitops_server.models import CephEvent

from ceph_gitops_server.git_manager import GitManager


@pytest.fixture
def git_manager():
    with tempfile.TemporaryDirectory() as d:
        gm = GitManager(
            repo_path=d,
            author_name="test",
            author_email="test@test.com",
        )
        gm.init_repo()
        yield gm


def _make_event(**kwargs) -> CephEvent:
    defaults = {
        "cluster_name": "test-cluster",
        "cluster_fsid": "test-fsid",
        "timestamp": datetime(2026, 2, 10, 14, 32, 15, tzinfo=timezone.utc),
        "entity": "client.admin",
        "command": "ceph config set osd osd_max_backfills 2",
        "event_type": "config",
        "scope": "osd",
        "description": "set osd_max_backfills to 2 for osd",
        "source": "audit_channel",
    }
    defaults.update(kwargs)
    return CephEvent(**defaults)


def test_init_repo(git_manager):
    """Test that repo is initialized with proper structure."""
    repo_path = git_manager.repo_path

    assert (repo_path / ".git").exists()
    assert (repo_path / "overrides" / "global.yml").exists()
    assert (repo_path / "overrides" / "osd.yml").exists()
    assert (repo_path / "cluster_state" / "pools.yml").exists()
    assert (repo_path / "cluster_state" / "crush_map.yml").exists()
    assert (repo_path / "cluster_state" / "auth.yml").exists()
    assert (repo_path / "cluster_state" / "cluster_info.yml").exists()
    assert (repo_path / ".ceph-gitops" / "metadata.yml").exists()


def test_init_repo_idempotent():
    """Test that calling init_repo twice doesn't fail."""
    with tempfile.TemporaryDirectory() as d:
        gm = GitManager(repo_path=d)
        gm.init_repo()
        gm.init_repo()  # Should not raise


def test_ensure_pending_branch(git_manager):
    branch = git_manager.ensure_pending_branch()
    assert branch == "changes/pending"
    assert git_manager.get_current_branch() == "changes/pending"


def test_ensure_pending_branch_idempotent(git_manager):
    branch1 = git_manager.ensure_pending_branch()
    branch2 = git_manager.ensure_pending_branch()
    assert branch1 == branch2


def test_commit_event(git_manager):
    git_manager.ensure_pending_branch()
    event = _make_event()

    sha = git_manager.commit_event(event)
    assert sha is not None
    assert len(sha) == 40  # Full SHA

    # Verify commit message format
    commit = git_manager.repo.head.commit
    assert commit.message.startswith("config(osd):")
    assert "Entity: client.admin" in commit.message
    assert "Cluster: test-cluster" in commit.message


def test_commit_event_creates_empty_commit(git_manager):
    """commit_event always creates a commit even with no file changes."""
    git_manager.ensure_pending_branch()
    event = _make_event()

    before_sha = git_manager.get_last_commit_sha()
    sha = git_manager.commit_event(event)

    assert sha != before_sha
    # No files should have been modified (state_file writing was removed)
    osd_config = git_manager.repo_path / "overrides" / "osd.yml"
    content = osd_config.read_text()
    assert "osd_max_backfills" not in content


def test_commit_if_changed_with_changes(git_manager):
    """commit_if_changed creates a commit when files differ."""
    git_manager.ensure_pending_branch()

    # Write a new file
    (git_manager.repo_path / "test.txt").write_text("hello")

    sha = git_manager.commit_if_changed("test: add file")
    assert sha is not None
    assert len(sha) == 40


def test_commit_if_changed_no_changes(git_manager):
    """commit_if_changed returns None when nothing changed."""
    git_manager.ensure_pending_branch()

    sha = git_manager.commit_if_changed("test: no-op")
    assert sha is None


def test_get_pending_branch_commits(git_manager):
    git_manager.ensure_pending_branch()

    # Commit two events
    git_manager.commit_event(_make_event(command="ceph config set osd osd_max_backfills 2"))
    git_manager.commit_event(_make_event(command="ceph config set osd osd_scrub_begin_hour 22"))

    commits = git_manager.get_pending_branch_commits()
    assert len(commits) == 2


def test_no_commits_returns_empty(git_manager):
    commits = git_manager.get_pending_branch_commits()
    assert commits == []


def test_pending_branch_recreated_after_merge(git_manager):
    """After merging pending into main, ensure_pending_branch(sync=True) recreates it."""

    # Create pending branch with a commit
    git_manager.ensure_pending_branch()
    (git_manager.repo_path / "test.txt").write_text("change")
    git_manager.repo.git.add("test.txt")
    git_manager.repo.index.commit(
        "test commit",
        author=gitmod.Actor("test", "test@test.com"),
        committer=gitmod.Actor("test", "test@test.com"),
    )
    pending_sha = git_manager.repo.head.commit.hexsha

    # Simulate merge: fast-forward main to include pending's commit
    main = git_manager.get_main_branch()
    main.set_commit(pending_sha)

    # ensure_pending_branch(sync=True) should detect merge, delete, and recreate
    branch = git_manager.ensure_pending_branch(sync=True)
    assert branch == "changes/pending"
    # New branch should have no commits ahead of main
    commits = git_manager.get_pending_branch_commits()
    assert len(commits) == 0


def test_init_repo_pushes_main_to_empty_remote():
    """init_repo pushes the initial commit when remote is an empty bare repo."""
    with tempfile.TemporaryDirectory() as workdir, \
         tempfile.TemporaryDirectory() as bare_dir:
        bare_repo = gitmod.Repo.init(bare_dir, bare=True)

        gm = GitManager(
            repo_path=workdir,
            remote_url=bare_dir,
            author_name="test",
            author_email="test@test.com",
        )
        gm.init_repo()

        # Verify the bare remote now has a branch with the initial commit
        bare_repo = gitmod.Repo(bare_dir)
        assert len(list(bare_repo.branches)) == 1
        main_name = bare_repo.branches[0].name
        assert main_name in ("main", "master")
        assert bare_repo.branches[0].commit.message.startswith(
            "chore: initialize ceph-gitops repository"
        )


def test_init_repo_does_not_push_on_reopen():
    """Opening an existing repo does not trigger a push."""
    with tempfile.TemporaryDirectory() as workdir, \
         tempfile.TemporaryDirectory() as bare_dir:
        gitmod.Repo.init(bare_dir, bare=True)

        gm = GitManager(
            repo_path=workdir,
            remote_url=bare_dir,
            author_name="test",
            author_email="test@test.com",
        )
        gm.init_repo()  # First call: creates and pushes

        # Re-open — should be a no-op
        gm2 = GitManager(
            repo_path=workdir,
            remote_url=bare_dir,
            author_name="test",
            author_email="test@test.com",
        )
        gm2.init_repo()

        # Remote should still have exactly 1 commit
        bare_repo = gitmod.Repo(bare_dir)
        assert bare_repo.head.commit.message.startswith(
            "chore: initialize ceph-gitops repository"
        )


def test_multiple_event_types(git_manager):
    git_manager.ensure_pending_branch()

    # Config event
    git_manager.commit_event(_make_event(event_type="config", scope="osd"))

    # Pool event
    git_manager.commit_event(_make_event(
        event_type="pool",
        scope="pool/rbd",
        command="ceph osd pool create rbd 128",
        description="create pool rbd",
    ))

    commits = git_manager.get_pending_branch_commits()
    assert len(commits) == 2
