"""Tests for agent config loading."""

import os
import tempfile

import pytest
import yaml

from ceph_gitops_agent.config import load_agent_config


def _write_config(data: dict) -> str:
    """Write config dict to a temp YAML file and return the path."""
    f = tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False)
    yaml.dump(data, f)
    f.close()
    return f.name


def test_load_minimal_config():
    path = _write_config({
        "server": {"url": "https://server:8080"},
    })
    try:
        config = load_agent_config(path)
        assert config.server.url == "https://server:8080"
        assert config.cluster_name == "ceph"
        assert config.watcher.type == "audit_channel"
        assert config.health.port == 8081
    finally:
        os.unlink(path)


def test_load_full_config():
    path = _write_config({
        "cluster_name": "prod-ceph-01",
        "cluster_fsid": "12345678-abcd-1234-abcd-123456789abc",
        "watcher": {"type": "log_file", "path": "/var/log/ceph/audit.log"},
        "server": {
            "url": "https://server:8080",
            "token": "mytoken",
            "retry_max": 5,
            "retry_backoff_seconds": 10,
        },
        "queue": {"path": "/tmp/queue", "max_size_mb": 50},
        "health": {"port": 9090},
    })
    try:
        config = load_agent_config(path)
        assert config.cluster_name == "prod-ceph-01"
        assert config.watcher.type == "log_file"
        assert config.watcher.path == "/var/log/ceph/audit.log"
        assert config.server.token == "mytoken"
        assert config.server.retry_max == 5
        assert config.queue.max_size_mb == 50
        assert config.health.port == 9090
    finally:
        os.unlink(path)


def test_env_var_resolution():
    os.environ["TEST_GITOPS_TOKEN"] = "secret123"
    try:
        path = _write_config({
            "server": {
                "url": "https://server:8080",
                "token": "${TEST_GITOPS_TOKEN}",
            },
        })
        try:
            config = load_agent_config(path)
            assert config.server.token == "secret123"
        finally:
            os.unlink(path)
    finally:
        del os.environ["TEST_GITOPS_TOKEN"]


def test_log_file_watcher_requires_path():
    path = _write_config({
        "watcher": {"type": "log_file"},
        "server": {"url": "https://server:8080"},
    })
    try:
        with pytest.raises(Exception):
            load_agent_config(path)
    finally:
        os.unlink(path)


def test_journal_watcher_requires_unit():
    path = _write_config({
        "watcher": {"type": "journal"},
        "server": {"url": "https://server:8080"},
    })
    try:
        with pytest.raises(Exception):
            load_agent_config(path)
    finally:
        os.unlink(path)
