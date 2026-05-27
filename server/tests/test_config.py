"""Tests for server config loading."""

import os
import tempfile

import yaml

from ceph_gitops_server.config import ServerConfig, load_server_config

# Dummy PR config to satisfy PRConfig validation (tests don't exercise PR logic)
_DUMMY_PR = {"backend": "github", "github": {"token": "dummy", "repo": "dummy/repo"}}


def _write_config(data: dict) -> str:
    f = tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False)
    yaml.dump(data, f)
    f.close()
    return f.name


def test_load_minimal_config():
    path = _write_config({"pr": _DUMMY_PR})
    try:
        config = load_server_config(path)
        assert config.server.port == 8080
        assert config.dedup.window_seconds == 5
    finally:
        os.unlink(path)


def test_load_full_config():
    path = _write_config({
        "server": {"host": "127.0.0.1", "port": 9090, "auth_token": "mytoken"},
        "clusters": [{"name": "prod", "fsid": "1234-5678"}],
        "git": {
            "repo_path": "/tmp/test-repo",
            "remote_url": "git@github.com:org/repo.git",
        },
        "pr": {"backend": "gitlab", "schedule": "0 22 * * *",
               "gitlab": {"url": "https://gl.example.com", "token": "t", "project_id": 1}},
        "dedup": {"window_seconds": 10},
    })
    try:
        config = load_server_config(path)
        assert config.server.host == "127.0.0.1"
        assert config.server.port == 9090
        assert len(config.clusters) == 1
        assert config.clusters[0].name == "prod"
        assert config.pr.backend == "gitlab"
        assert config.dedup.window_seconds == 10
    finally:
        os.unlink(path)


def test_env_var_resolution():
    os.environ["TEST_SERVER_TOKEN"] = "supersecret"
    try:
        path = _write_config({
            "server": {"auth_token": "${TEST_SERVER_TOKEN}"},
            "pr": _DUMMY_PR,
        })
        try:
            config = load_server_config(path)
            assert config.server.auth_token == "supersecret"
        finally:
            os.unlink(path)
    finally:
        del os.environ["TEST_SERVER_TOKEN"]


def test_cluster_auth_token_field():
    config = ServerConfig(
        clusters=[
            {"name": "cl1", "fsid": "fsid-1", "auth_token": "tok-1"},
            {"name": "cl2", "fsid": "fsid-2"},
        ],
        pr=_DUMMY_PR,
    )
    assert config.clusters[0].auth_token == "tok-1"
    assert config.clusters[1].auth_token == ""


def test_get_cluster_by_fsid():
    config = ServerConfig(
        clusters=[
            {"name": "cl1", "fsid": "fsid-1"},
            {"name": "cl2", "fsid": "fsid-2"},
        ],
        pr=_DUMMY_PR,
    )
    assert config.get_cluster_by_fsid("fsid-1").name == "cl1"
    assert config.get_cluster_by_fsid("fsid-2").name == "cl2"
    assert config.get_cluster_by_fsid("unknown") is None


def test_build_token_to_fsids_map_per_cluster_only():
    config = ServerConfig(
        clusters=[
            {"name": "cl1", "fsid": "fsid-1", "auth_token": "tok-a"},
            {"name": "cl2", "fsid": "fsid-2", "auth_token": "tok-b"},
        ],
        pr=_DUMMY_PR,
    )
    token_map = config.build_token_to_fsids_map()
    assert token_map == {"tok-a": {"fsid-1"}, "tok-b": {"fsid-2"}}


def test_build_token_to_fsids_map_global_only():
    config = ServerConfig(
        server={"auth_token": "global-tok"},
        clusters=[
            {"name": "cl1", "fsid": "fsid-1"},
            {"name": "cl2", "fsid": "fsid-2"},
        ],
        pr=_DUMMY_PR,
    )
    token_map = config.build_token_to_fsids_map()
    assert token_map == {"global-tok": {"fsid-1", "fsid-2"}}


def test_build_token_to_fsids_map_mixed():
    config = ServerConfig(
        server={"auth_token": "global-tok"},
        clusters=[
            {"name": "cl1", "fsid": "fsid-1", "auth_token": "tok-a"},
            {"name": "cl2", "fsid": "fsid-2"},
        ],
        pr=_DUMMY_PR,
    )
    token_map = config.build_token_to_fsids_map()
    assert token_map["global-tok"] == {"fsid-1", "fsid-2"}
    assert token_map["tok-a"] == {"fsid-1"}


def test_build_token_to_fsids_map_empty():
    config = ServerConfig(
        clusters=[
            {"name": "cl1", "fsid": "fsid-1"},
        ],
        pr=_DUMMY_PR,
    )
    token_map = config.build_token_to_fsids_map()
    assert token_map == {}
