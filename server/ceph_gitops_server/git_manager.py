"""Git operations: init repo, commit, branch management, push."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

import git

import shlex

from ._validation import sanitize_commit_field
from .constants import COMMIT_MESSAGE_TEMPLATE, PENDING_BRANCH
from .models import CephEvent

logger = logging.getLogger(__name__)

_REPO_README = """\
# Ceph Cluster Configuration (GitOps)

This repository is automatically maintained by **ceph-gitops**. It tracks
the running configuration of a Ceph cluster so that every change is
version-controlled, reviewable, and auditable.

> **Do not edit files in this repo manually.** Changes flow from the
> cluster to this repo, not the other way around. To approve pending
> changes, review and merge the open Pull Request.

## Directory layout

```
overrides/              Ceph config overrides (ceph config dump)
  global.yml              Section-level: applies to all daemons
  mon.yml                 Section-level: all mon daemons
  osd.yml, mgr.yml, ...
  per_daemon/             Daemon-specific overrides
    osd.0.yml               Only osd.0
    client.rgw.*.yml        Per-RGW instance
  all.yml                 Summary: every override vs Ceph defaults

cluster_state/          Read-only cluster state snapshots
  pools.yml               Pool definitions (osd pool ls detail)
  crush_map.yml           CRUSH topology (osd crush dump)
  auth.yml                cephx entities and capabilities (no secrets)
  cluster_info.yml        Cluster FSID and health status

last_agent_audit.log    Recent config commands observed by the agent
```

## How it works

1. **Agents** on each mon node watch for config changes via the Ceph audit
   channel and periodically dump the full cluster state.
2. **The server** receives events and state dumps, writes them to a daily
   branch, and opens a Pull Request.
3. **You review** the PR to see exactly what changed. Merging the PR
   marks those changes as approved.
4. The `main` branch always reflects the **last approved** cluster state.

## Branches

| Branch | Purpose |
|--------|---------|
| `main` | Last approved configuration (read-only, updated via PR merge) |
| `changes/pending` | Daily accumulation of config changes (auto-created) |
| `state` | Latest raw state dump from the cluster |
| `defaults` | Ceph built-in default values for comparison |
"""


class GitManager:
    """Manages the local git repository for tracking Ceph configuration state."""

    def __init__(
        self,
        repo_path: str,
        remote_url: str = "",
        ssh_key_path: str = "",
        author_name: str = "ceph-gitops",
        author_email: str = "ceph-gitops@example.com",
    ) -> None:
        self._repo_path = Path(repo_path)
        self._remote_url = remote_url
        self._ssh_key_path = ssh_key_path
        self._author_name = author_name
        self._author_email = author_email
        self._repo: git.Repo | None = None

    @property
    def repo(self) -> git.Repo:
        assert self._repo is not None, "GitManager not initialized. Call init_repo() first."
        return self._repo

    @property
    def repo_path(self) -> Path:
        """Read-only access to the repository path."""
        return self._repo_path

    def _git_env(self) -> dict[str, str]:
        """Return environment variables for git operations (e.g., SSH key)."""
        env = os.environ.copy()
        if self._ssh_key_path:
            # Use accept-new: trust on first connect, verify on subsequent.
            # Persist known hosts inside .git/ so they survive container
            # restarts and don't interfere with branch checkouts.
            known_hosts = self._repo_path / ".git" / "ceph-gitops-known-hosts"
            env["GIT_SSH_COMMAND"] = (
                f"ssh -i {shlex.quote(str(self._ssh_key_path))}"
                f" -o StrictHostKeyChecking=accept-new"
                f" -o UserKnownHostsFile={shlex.quote(str(known_hosts))}"
            )
        return env

    def _ensure_ssh_key(self) -> None:
        """Generate an SSH deploy key if one doesn't exist and log the public key."""
        if not self._ssh_key_path:
            return
        key_path = Path(self._ssh_key_path)
        if key_path.exists():
            pub_path = key_path.with_suffix(".pub")
            if not pub_path.exists():
                # Derive public key from private key
                result = subprocess.run(
                    ["ssh-keygen", "-y", "-f", str(key_path)],
                    capture_output=True, text=True,
                )
                if result.returncode == 0:
                    pub_path.write_text(result.stdout)
            if pub_path.exists():
                pub_key = pub_path.read_text().strip()
                logger.info(
                    "SSH deploy key found. Public key:\n\n%s\n\n"
                    "Add this key to your git remote under "
                    "Settings → Deploy Keys (with write access).",
                    pub_key,
                )
            return
        key_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-f", str(key_path),
             "-N", "", "-C", "ceph-gitops-deploy-key"],
            check=True,
            capture_output=True,
        )
        pub_key = key_path.with_suffix(".pub").read_text().strip()
        logger.info(
            "Generated new SSH deploy key at %s. Public key:\n\n%s\n\n"
            "Add this key to your git remote under "
            "Settings → Deploy Keys (with write access).",
            key_path,
            pub_key,
        )

    def init_repo(self) -> None:
        """Initialize or open the git repository."""
        self._ensure_ssh_key()
        self._repo_path.mkdir(parents=True, exist_ok=True)

        # Check for .git/HEAD (not just .git/) so a phantom .git/ directory
        # created as a side effect of mkdir-ing the SSH key parent doesn't
        # trick us into the "open existing repo" branch.
        if (self._repo_path / ".git" / "HEAD").exists():
            self._repo = git.Repo(self._repo_path)
            logger.info("Opened existing repo at %s", self._repo_path)
            self._ensure_git_exclude()
            self._cleanup_stale_root_gitignore()
            self._create_repo_structure()
            self._push_missing_branches()
        else:
            # Try to clone from remote first to share history
            if self._remote_url and self._try_clone():
                self._ensure_repo_structure()
                return

            # No remote or clone failed — initialize fresh
            self._repo = git.Repo.init(self._repo_path, initial_branch="main")
            logger.info("Initialized new repo at %s", self._repo_path)

            # Install repo-local ignores in .git/info/exclude before
            # creating the initial tree, so the SSH-key path is always
            # ignored regardless of branch.
            self._ensure_git_exclude()
            # Create initial structure
            self._create_repo_structure()

            # Configure remote
            if self._remote_url:
                if "origin" not in [r.name for r in self._repo.remotes]:
                    self._repo.create_remote("origin", self._remote_url)

            # Initial commit — use git.add() to properly exclude .git/
            self._repo.git.add(".")
            self._repo.index.commit(
                "chore: initialize ceph-gitops repository",
                author=git.Actor(self._author_name, self._author_email),
                committer=git.Actor(self._author_name, self._author_email),
            )
            logger.info("Created initial commit")

            # Push initial commit to establish main branch on remote
            if self._remote_url:
                main_name = self.repo.active_branch.name
                if not self.push(main_name):
                    logger.warning(
                        "Failed to push initial %s branch to remote; "
                        "will retry on next sync",
                        main_name,
                    )

    def _try_clone(self) -> bool:
        """Try to clone the remote repo. Returns True on success."""
        import shutil

        try:
            env = self._git_env()
            self._repo = git.Repo.clone_from(
                self._remote_url,
                self._repo_path,
                env=env,
            )
            logger.info("Cloned remote repo to %s", self._repo_path)
            return True
        except git.GitCommandError as e:
            logger.warning("Clone failed (remote may be empty): %s", e)
            # Clean up partial clone
            git_dir = self._repo_path / ".git"
            if git_dir.exists():
                shutil.rmtree(git_dir)
            self._repo = None
            return False

    def _ensure_repo_structure(self) -> None:
        """Ensure the cloned repo has the expected directory structure."""
        self._ensure_git_exclude()
        self._cleanup_stale_root_gitignore()
        self._create_repo_structure()
        # Stage and commit any new structure files
        self._repo.git.add(".")
        if self._repo.is_dirty() or self._repo.index.diff("HEAD"):
            self._repo.index.commit(
                "chore: initialize ceph-gitops repository structure",
                author=git.Actor(self._author_name, self._author_email),
                committer=git.Actor(self._author_name, self._author_email),
            )
            logger.info("Committed initial repo structure")

            # Push initial commit to establish main branch on remote
            if self._remote_url:
                main_name = self.repo.active_branch.name
                if not self.push(main_name):
                    logger.warning(
                        "Failed to push initial %s branch to remote; "
                        "will retry on next sync",
                        main_name,
                    )

    def _push_missing_branches(self) -> None:
        """Push local branches that don't exist on the remote.

        Handles the case where the remote repo was deleted and recreated
        while the local repo still has state/defaults/main branches.
        """
        if not self._remote_url:
            return
        try:
            remote = self.repo.remote("origin")
            remote.fetch(env=self._git_env(), prune=True)
        except git.GitCommandError as e:
            logger.warning("Fetch failed during branch sync: %s", e)
            return

        remote_names = {ref.remote_head for ref in remote.refs}
        for branch in self.repo.branches:
            if branch.name in remote_names:
                continue
            if self.push(branch.name):
                logger.info("Pushed missing branch %s to remote", branch.name)
            else:
                logger.warning("Failed to push branch %s to remote", branch.name)

    # Historical auto-generated content of the now-obsolete root .gitignore.
    # We look for this exact string when cleaning up stale files left over
    # from older server versions that wrote .gitignore into the working
    # tree. Content match guards against clobbering a user-added file.
    _LEGACY_GITIGNORE_CONTENT = (
        "# SSH deploy key (auto-generated, untracked)\n.ceph-gitops/ssh/\n"
    )
    # Pattern written to .git/info/exclude so repo-local ignores don't
    # need to live as a tracked (or conflicting untracked) file in the
    # working tree. Kept deliberately minimal.
    _GIT_EXCLUDE_MARKER = "# ceph-gitops auto-managed (do not remove)"
    _GIT_EXCLUDE_CONTENT = (
        f"{_GIT_EXCLUDE_MARKER}\n"
        "# SSH deploy key directory (never populated in-repo, but kept as\n"
        "# a defensive guard in case any tooling ever stages one).\n"
        ".ceph-gitops/ssh/\n"
    )

    def _ensure_git_exclude(self) -> None:
        """Write ceph-gitops ignore rules to .git/info/exclude.

        This is the correct git-native mechanism for repo-local ignores
        that should not be tracked on any branch. Idempotent: overwrites
        only if our marker line is missing or content drifted.
        """
        exclude_path = self._repo_path / ".git" / "info" / "exclude"
        try:
            existing = exclude_path.read_text() if exclude_path.exists() else ""
        except OSError as e:
            logger.warning("Could not read %s: %s", exclude_path, e)
            return
        if self._GIT_EXCLUDE_MARKER in existing:
            return
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        # Preserve any pre-existing user content above ours.
        new_content = existing.rstrip("\n")
        if new_content:
            new_content += "\n\n"
        new_content += self._GIT_EXCLUDE_CONTENT
        try:
            exclude_path.write_text(new_content)
            logger.info("Installed ceph-gitops rules in .git/info/exclude")
        except OSError as e:
            logger.warning("Could not write %s: %s", exclude_path, e)

    def _cleanup_stale_root_gitignore(self) -> None:
        """Remove a leftover untracked .gitignore at the repo root.

        Older server versions wrote an auto-generated .gitignore to the
        working tree whose content was identical across restarts. If the
        currently checked-out branch does not track .gitignore, it stays
        as an untracked file — and then blocks any checkout to a branch
        that DOES track its own .gitignore ("error: The following
        untracked working tree files would be overwritten by checkout").

        Only remove the file if its content matches the known legacy
        bytes, so we never clobber a user-added .gitignore.
        """
        gitignore_path = self._repo_path / ".gitignore"
        if not gitignore_path.exists():
            return
        try:
            content = gitignore_path.read_text()
        except OSError as e:
            logger.warning("Could not read %s: %s", gitignore_path, e)
            return
        if content != self._LEGACY_GITIGNORE_CONTENT:
            # Either user-added, or drifted — leave it alone.
            return
        # Only remove if it's UNTRACKED on the current branch. If it's
        # tracked (e.g. on defaults/state branches that inherited it
        # from an older init), leave git to manage it.
        try:
            tracked = self._repo.git.ls_files("--", ".gitignore").strip()
        except git.GitCommandError as e:
            logger.warning("ls-files .gitignore failed: %s", e)
            return
        if tracked:
            return
        try:
            gitignore_path.unlink()
            logger.info(
                "Removed stale untracked legacy .gitignore "
                "(now handled via .git/info/exclude)"
            )
        except OSError as e:
            logger.warning("Could not remove %s: %s", gitignore_path, e)

    def _create_repo_structure(self) -> None:
        """Create the initial directory/file structure in the repo."""
        dirs = [
            self._repo_path / "overrides" / "per_daemon",
            self._repo_path / "cluster_state",
            self._repo_path / ".ceph-gitops",
        ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)

        # Create placeholder files
        files = {
            "overrides/global.yml": "# Global Ceph configuration\n---\n",
            "overrides/mon.yml": "# Mon configuration\n---\n",
            "overrides/osd.yml": "# OSD configuration\n---\n",
            "overrides/mgr.yml": "# Manager configuration\n---\n",
            "overrides/mds.yml": "# MDS configuration\n---\n",
            "overrides/client.yml": "# Client configuration\n---\n",
            "cluster_state/pools.yml": "# Pool definitions\n---\npools: []\n",
            "cluster_state/crush_map.yml": "# CRUSH map (decompiled)\n---\n",
            "cluster_state/auth.yml": "# cephx entities and capabilities (no secrets)\n---\nentities: []\n",
            "cluster_state/cluster_info.yml": "# Cluster information\n---\nfsid: \"\"\nversion: \"\"\n",
            ".ceph-gitops/metadata.yml": "# ceph-gitops sync metadata\n---\nschema_version: 2\n",
            # NOTE: .gitignore is intentionally NOT written here. Any repo-
            # local ignore rules live in .git/info/exclude (outside the
            # working tree) so they can't conflict with branches that
            # track a .gitignore of their own. See _ensure_git_exclude().
            "README.md": _REPO_README,
        }
        for relpath, content in files.items():
            filepath = self._repo_path / relpath
            filepath.parent.mkdir(parents=True, exist_ok=True)
            if not filepath.exists():
                filepath.write_text(content)

    def _ensure_named_branch(self, branch_name: str) -> str:
        """Ensure a named branch exists (created from main if needed) and check it out."""
        existing = [b.name for b in self.repo.branches]
        if branch_name not in existing:
            main_branch = self.get_main_branch()
            self.repo.create_head(branch_name, main_branch.commit)
            logger.info("Created branch: %s", branch_name)
        self.repo.heads[branch_name].checkout()
        return branch_name

    def ensure_state_branch(self) -> str:
        """Ensure the state branch exists. Returns the branch name."""
        return self._ensure_named_branch("state")

    def ensure_defaults_branch(self) -> str:
        """Ensure the defaults branch exists. Returns the branch name."""
        return self._ensure_named_branch("defaults")

    def ensure_pending_branch(self, sync: bool = False) -> str:
        """Ensure the pending changes branch exists. Returns branch name.

        Args:
            sync: If True, fetch remote and detect merged PRs (used by PR creation).
                  If False, lightweight checkout only (used per-event).
        """
        branch_name = PENDING_BRANCH
        existing = [b.name for b in self.repo.branches]

        if sync:
            self._sync_main_from_remote()
            if branch_name in existing and self._is_branch_merged(branch_name):
                self._delete_local_branch(branch_name)
                existing = [b.name for b in self.repo.branches]

        if branch_name not in existing:
            if not sync:
                self._sync_main_from_remote()
            main_branch = self.get_main_branch()
            self.repo.create_head(branch_name, main_branch.commit)
            logger.info("Created pending branch: %s", branch_name)

        self.repo.heads[branch_name].checkout()
        return branch_name

    def _is_branch_merged(self, branch_name: str) -> bool:
        """Check if branch is merged (regular, squash, or rebase merge)."""
        main = self.get_main_branch()
        branch = self.repo.heads[branch_name]
        if main.commit == branch.commit:
            return True
        # Regular merge: commit ancestry
        try:
            self.repo.git.merge_base(
                "--is-ancestor", branch.commit.hexsha, main.commit.hexsha
            )
            return True
        except git.GitCommandError:
            pass
        # Squash/rebase: remote ref deleted after merge means the branch
        # was merged.  Guard: main must have advanced past the fork point
        # (squash merge creates a new commit on main).  Without this,
        # never-pushed branches whose remote ref simply doesn't exist
        # would be falsely treated as merged.
        if self._remote_url:
            remote_ref = f"origin/{branch_name}"
            if remote_ref not in [ref.name for ref in self.repo.remotes.origin.refs]:
                merge_base = self.repo.git.merge_base(
                    main.commit.hexsha, branch.commit.hexsha
                )
                if merge_base != main.commit.hexsha:
                    logger.info(
                        "Remote ref %s absent and main advanced past "
                        "fork point, treating %s as merged",
                        remote_ref, branch_name,
                    )
                    return True
        return False

    def _delete_local_branch(self, branch_name: str) -> None:
        """Delete a local branch and its remote ref (switch to main first)."""
        main = self.get_main_branch()
        main.checkout()
        self.repo.delete_head(branch_name, force=True)
        logger.info("Deleted merged branch: %s", branch_name)

        # Also delete the remote ref so the next push isn't rejected
        if self._remote_url:
            try:
                remote = self.repo.remote("origin")
                remote.push(f":{branch_name}", env=self._git_env())
                logger.info("Deleted remote branch: %s", branch_name)
            except git.GitCommandError:
                logger.debug("Remote branch %s already gone", branch_name)

    def _sync_main_from_remote(self) -> None:
        """Fetch from remote and fast-forward local main to match."""
        if not self._remote_url:
            return

        try:
            remote = self.repo.remote("origin")
            remote.fetch(env=self._git_env(), prune=True)
            logger.info("Fetched from remote")

            main_branch = self.get_main_branch()
            remote_ref = f"origin/{main_branch.name}"

            if remote_ref in [ref.name for ref in self.repo.remotes.origin.refs]:
                remote_commit = self.repo.remotes.origin.refs[main_branch.name].commit
                if main_branch.commit != remote_commit:
                    main_branch.set_commit(remote_commit)
                    logger.info(
                        "Fast-forwarded local %s to %s",
                        main_branch.name,
                        remote_commit.hexsha[:8],
                    )
        except git.GitCommandError as e:
            logger.warning("Failed to sync main from remote: %s", e)

    def get_main_branch(self) -> git.Head:
        """Get the main branch (main or master)."""
        for name in ("main", "master"):
            if name in [b.name for b in self.repo.branches]:
                return self.repo.heads[name]
        # Fallback to HEAD
        return self.repo.head.reference

    def commit_event(self, event: CephEvent) -> str:
        """Create a commit for a Ceph event. Returns the commit SHA."""
        # Sanitize agent-provided fields to prevent git trailer injection
        message = COMMIT_MESSAGE_TEMPLATE.format(
            type=event.event_type,
            scope=sanitize_commit_field(event.scope or event.event_type, max_length=256),
            description=sanitize_commit_field(event.description or event.command, max_length=1024),
            entity=sanitize_commit_field(event.entity, max_length=128),
            cluster=sanitize_commit_field(event.cluster_name, max_length=128),
            command=sanitize_commit_field(event.command, max_length=4096),
            timestamp=event.timestamp.isoformat(),
            source=sanitize_commit_field(event.source, max_length=64),
        )

        commit = self.repo.index.commit(
            message,
            author=git.Actor(self._author_name, self._author_email),
            committer=git.Actor(self._author_name, self._author_email),
        )

        logger.info("Committed: %s (%s)", commit.hexsha[:8], event.description)
        self._run_gc()
        return commit.hexsha

    def commit_if_changed(self, message: str, paths: str | list[str] = ".") -> str | None:
        """Stage paths, commit if changed, run gc. Returns SHA or None."""
        if isinstance(paths, str):
            self.repo.git.add(paths)
        else:
            for p in paths:
                self.repo.git.add(p)

        if not self.repo.index.diff("HEAD"):
            return None

        commit = self.repo.index.commit(
            message,
            author=git.Actor(self._author_name, self._author_email),
            committer=git.Actor(self._author_name, self._author_email),
        )
        self._run_gc()
        return commit.hexsha

    def _run_gc(self) -> None:
        """Run git gc --auto to pack loose objects when thresholds are exceeded."""
        try:
            self.repo.git.gc("--auto")
        except git.GitCommandError as e:
            logger.warning("git gc --auto failed: %s", e)

    def push(self, branch: str | None = None) -> bool:
        """Push a branch to the remote. Returns True on success."""
        if not self._remote_url:
            logger.warning("No remote URL configured, skipping push")
            return False

        try:
            remote = self.repo.remote("origin")
            if branch:
                push_info = remote.push(branch, env=self._git_env())
            else:
                push_info = remote.push(env=self._git_env())

            # Check push results for errors
            for info in push_info:
                if info.flags & info.ERROR:
                    logger.error("Push failed for %s: %s", info.local_ref, info.summary)
                    return False

            logger.info("Pushed to remote: %s", branch or "default")
            return True
        except git.GitCommandError as e:
            logger.error("Failed to push: %s", e)
            return False

    def get_pending_branch_commits(self) -> list[git.Commit]:
        """Get all commits on the pending branch that aren't on main."""
        branch_name = PENDING_BRANCH
        if branch_name not in [b.name for b in self.repo.branches]:
            return []

        main = self.get_main_branch()
        pending = self.repo.heads[branch_name]

        return list(self.repo.iter_commits(f"{main.commit}..{pending.commit}"))

    def get_current_branch(self) -> str:
        """Return the name of the currently checked out branch."""
        return self.repo.active_branch.name

    def get_last_commit_sha(self) -> str:
        """Return the SHA of the latest commit."""
        return self.repo.head.commit.hexsha
