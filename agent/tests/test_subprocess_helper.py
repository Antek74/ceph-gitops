"""Tests for agent._subprocess helpers (build_argv, validate_name)."""

import pytest

from ceph_gitops_agent._subprocess import build_argv, validate_name


class TestBuildArgv:
    """Tests for build_argv()."""

    def test_simple_command(self):
        assert build_argv("", "ceph", "fsid") == ["ceph", "fsid"]

    def test_prefix_split(self):
        argv = build_argv("nsenter -t 1 -m -- sudo", "ceph", "fsid")
        assert argv == ["nsenter", "-t", "1", "-m", "--", "sudo", "ceph", "fsid"]

    def test_empty_prefix(self):
        argv = build_argv("", "ceph", "config", "dump", "--format=json")
        assert argv == ["ceph", "config", "dump", "--format=json"]

    def test_ceph_user_injection(self):
        argv = build_argv("", "ceph", "config", "dump", ceph_user="client.gitops-agent")
        assert argv == ["ceph", "--name", "client.gitops-agent", "config", "dump"]

    def test_ceph_user_with_prefix(self):
        argv = build_argv(
            "nsenter -t 1 -m -- sudo",
            "ceph", "status", "--format=json",
            ceph_user="client.gitops-agent",
        )
        assert argv == [
            "nsenter", "-t", "1", "-m", "--", "sudo",
            "ceph", "--name", "client.gitops-agent",
            "status", "--format=json",
        ]

    def test_ceph_user_not_injected_for_non_ceph(self):
        """--name should NOT be injected for non-ceph commands like tail, journalctl."""
        argv = build_argv("", "tail", "-n", "0", "-F", "/var/log/ceph/mon.log", ceph_user="client.x")
        assert argv == ["tail", "-n", "0", "-F", "/var/log/ceph/mon.log"]

    def test_ceph_user_empty_string_no_injection(self):
        argv = build_argv("", "ceph", "fsid", ceph_user="")
        assert argv == ["ceph", "fsid"]

    def test_bash_c_command(self):
        argv = build_argv("nsenter -t 1 -m -- sudo", "bash", "-c", "ls /var/log/ceph/*.log")
        assert argv == [
            "nsenter", "-t", "1", "-m", "--", "sudo",
            "bash", "-c", "ls /var/log/ceph/*.log",
        ]

    def test_prefix_with_trailing_spaces(self):
        argv = build_argv("sudo  ", "ceph", "fsid")
        assert argv == ["sudo", "ceph", "fsid"]

    def test_no_args(self):
        argv = build_argv("")
        assert argv == []

    def test_prefix_only(self):
        argv = build_argv("sudo")
        assert argv == ["sudo"]

    def test_ceph_user_with_watch_channel(self):
        argv = build_argv("", "ceph", "-w", "--watch-channel=audit", ceph_user="client.gitops-agent")
        assert argv == ["ceph", "--name", "client.gitops-agent", "-w", "--watch-channel=audit"]


class TestValidateName:
    """Tests for validate_name()."""

    def test_simple_name(self):
        assert validate_name("mon-a") == "mon-a"

    def test_dotted_name(self):
        assert validate_name("mon.host01") == "mon.host01"

    def test_underscore_name(self):
        assert validate_name("osd_pool_default_size") == "osd_pool_default_size"

    def test_alphanumeric(self):
        assert validate_name("abc123") == "abc123"

    def test_single_char(self):
        assert validate_name("a") == "a"

    def test_empty_string_raises(self):
        with pytest.raises(ValueError, match="Invalid name"):
            validate_name("")

    def test_shell_metachar_semicolon(self):
        with pytest.raises(ValueError, match="Invalid name"):
            validate_name("a; rm -rf /")

    def test_shell_metachar_pipe(self):
        with pytest.raises(ValueError, match="Invalid name"):
            validate_name("a|b")

    def test_shell_metachar_dollar(self):
        with pytest.raises(ValueError, match="Invalid name"):
            validate_name("$(whoami)")

    def test_shell_metachar_backtick(self):
        with pytest.raises(ValueError, match="Invalid name"):
            validate_name("`id`")

    def test_space_rejected(self):
        with pytest.raises(ValueError, match="Invalid name"):
            validate_name("a b")

    def test_leading_hyphen_rejected(self):
        with pytest.raises(ValueError, match="Invalid name"):
            validate_name("-flag")

    def test_leading_dot_rejected(self):
        with pytest.raises(ValueError, match="Invalid name"):
            validate_name(".hidden")

    def test_slash_rejected(self):
        with pytest.raises(ValueError, match="Invalid name"):
            validate_name("path/traversal")
