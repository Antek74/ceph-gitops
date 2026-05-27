"""Tests for the container_log watcher and related config/detection."""

from unittest.mock import patch, MagicMock

import pytest

from ceph_gitops_agent.config import WatcherConfig
from ceph_gitops_agent.parser import parse_mon_log_line
from ceph_gitops_agent.watchers import create_watcher
from ceph_gitops_agent.watchers.container_log import ContainerLogWatcher


# --- Config validation ---


def test_container_log_config_valid():
    cfg = WatcherConfig(type="container_log", container="ceph-abc-mon-host1")
    assert cfg.container == "ceph-abc-mon-host1"
    assert cfg.runtime == "auto"


def test_container_log_config_requires_container():
    with pytest.raises(ValueError, match="watcher.container is required"):
        WatcherConfig(type="container_log", container="")


def test_runtime_validation_rejects_invalid():
    with pytest.raises(ValueError, match="watcher.runtime must be"):
        WatcherConfig(type="audit_channel", runtime="rkt")


def test_auto_type_skips_container_validation():
    cfg = WatcherConfig(type="auto")
    assert cfg.container == ""


# --- Factory ---


def test_create_container_log_watcher():
    w = create_watcher("container_log", container="ceph-abc-mon-host1", runtime="docker")
    assert isinstance(w, ContainerLogWatcher)


# --- Parser integration (real container log lines) ---


CONTAINER_LOG_JSON = (
    "debug 2026-03-19T18:30:37.538+0000 7fd0d75ee640  0 "
    "mon.ceph-mon-a@0(leader) e3 "
    'handle_command mon_command({"prefix": "config set", '
    '"who": "osd", "name": "osd_max_backfills", "value": "2"} v 0) v1'
)

CONTAINER_LOG_BRACKET = (
    "debug 2026-03-19T18:30:37.538+0000 7fd0d75ee640  0 "
    "mon.ceph-mon-a@0(leader) e3 "
    "handle_command mon_command([{prefix=config set, who=osd, "
    "name=osd_max_backfills, value=2}] v 0) v1"
)


def test_parse_container_log_json():
    event = parse_mon_log_line(
        CONTAINER_LOG_JSON, "test", "test-fsid", source="container_log"
    )
    assert event is not None
    assert event.event_type == "config"
    assert "osd_max_backfills" in event.command
    assert event.source == "container_log"


def test_parse_container_log_bracket():
    event = parse_mon_log_line(
        CONTAINER_LOG_BRACKET, "test", "test-fsid", source="container_log"
    )
    assert event is not None
    assert event.event_type == "config"


def test_parse_container_log_ignores_read_only():
    line = (
        "debug 2026-03-19T18:30:57.078+0000 7fd0d75ee640  0 "
        "mon.host@0(leader) e3 "
        'handle_command mon_command({"prefix":"df", "format":"json"} v 0) v1'
    )
    assert parse_mon_log_line(line, "test", "test-fsid") is None


# --- Detection helpers ---


def _run_result(returncode=0, stdout=""):
    r = MagicMock()
    r.returncode = returncode
    r.stdout = stdout
    return r


def _cmd_contains(argv, needle):
    """Check if any element of an argv list contains the needle string."""
    return any(needle in arg for arg in argv)


def test_detect_container_runtimes_podman_only():
    from ceph_gitops_agent.main import _detect_container_runtimes

    def fake(argv, **kw):
        return _run_result(0, "/usr/bin/podman\n") if _cmd_contains(argv, "podman") else _run_result(1)

    with patch("ceph_gitops_agent.main.subprocess.run", side_effect=fake):
        assert _detect_container_runtimes("") == ["podman"]


def test_detect_container_runtimes_docker_only():
    from ceph_gitops_agent.main import _detect_container_runtimes

    def fake(argv, **kw):
        return _run_result(0, "/usr/bin/docker\n") if _cmd_contains(argv, "docker") else _run_result(1)

    with patch("ceph_gitops_agent.main.subprocess.run", side_effect=fake):
        assert _detect_container_runtimes("") == ["docker"]


def test_detect_container_runtimes_both():
    from ceph_gitops_agent.main import _detect_container_runtimes

    def fake(argv, **kw):
        if _cmd_contains(argv, "podman"):
            return _run_result(0, "/usr/bin/podman\n")
        if _cmd_contains(argv, "docker"):
            return _run_result(0, "/usr/bin/docker\n")
        return _run_result(1)

    with patch("ceph_gitops_agent.main.subprocess.run", side_effect=fake):
        assert _detect_container_runtimes("") == ["podman", "docker"]


def test_detect_container_runtimes_none():
    from ceph_gitops_agent.main import _detect_container_runtimes

    with patch("ceph_gitops_agent.main.subprocess.run", return_value=_run_result(1)):
        assert _detect_container_runtimes("") == []


def test_detect_mon_container_with_fsid():
    from ceph_gitops_agent.main import _detect_mon_container

    with patch(
        "ceph_gitops_agent.main.subprocess.run",
        return_value=_run_result(0, "ceph-abc-mon-host01\nceph-abc-mgr-host01\n"),
    ):
        assert _detect_mon_container("", "docker", "abc") == "ceph-abc-mon-host01"


def test_detect_mon_container_no_match():
    from ceph_gitops_agent.main import _detect_mon_container

    with patch(
        "ceph_gitops_agent.main.subprocess.run",
        return_value=_run_result(0, "ceph-abc-mgr-host01\n"),
    ):
        assert _detect_mon_container("", "docker", "abc") is None


def test_detect_log_source_finds_container():
    from ceph_gitops_agent.main import _detect_log_source

    def fake(argv, **kw):
        if _cmd_contains(argv, "ls /var/log/ceph"):
            return _run_result(1)
        if _cmd_contains(argv, "podman"):
            if "ps" in argv:
                return _run_result(0, "ceph-abc-mon-host01\n")
            return _run_result(0, "/usr/bin/podman\n")
        return _run_result(1)

    with patch("ceph_gitops_agent.main.subprocess.run", side_effect=fake):
        wtype, kwargs = _detect_log_source("", fsid="abc")
        assert wtype == "container_log"
        assert kwargs["container"] == "ceph-abc-mon-host01"
        assert kwargs["runtime"] == "podman"
