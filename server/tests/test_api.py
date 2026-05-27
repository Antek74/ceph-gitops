"""Tests for the server API endpoints."""

import tempfile

import pytest
from fastapi.testclient import TestClient

from ceph_gitops_server.config import ServerConfig
from ceph_gitops_server.main import create_app


@pytest.fixture
def app():
    with tempfile.TemporaryDirectory() as repo_dir:
        config = ServerConfig(
            server={"host": "0.0.0.0", "port": 8080, "auth_token": "test-token"},
            clusters=[{"name": "test-cluster", "fsid": "test-fsid-1234"}],
            git={"repo_path": repo_dir},
            pr={"backend": "github", "github": {"token": "dummy", "repo": "dummy/repo"}},
            state_dump={"enabled": True},
        )
        app = create_app(config)
        yield app


@pytest.fixture
def client(app):
    return TestClient(app)


def test_health(client):
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "version" in data


def test_status_requires_auth(client):
    """Status endpoint requires authentication (M1 security fix)."""
    response = client.get("/api/v1/status")
    assert response.status_code == 401


def test_status_with_auth(client):
    response = client.get(
        "/api/v1/status",
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, list)


def test_events_requires_auth(client):
    response = client.post(
        "/api/v1/events",
        json={"events": []},
    )
    assert response.status_code == 401


def test_events_wrong_token(client):
    response = client.post(
        "/api/v1/events",
        json={"events": []},
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert response.status_code == 401


def test_events_empty_batch(client):
    response = client.post(
        "/api/v1/events",
        json={"events": []},
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["accepted"] == 0
    assert data["deduplicated"] == 0


def test_events_single_event(client):
    event = {
        "cluster_name": "test-cluster",
        "cluster_fsid": "test-fsid-1234",
        "timestamp": "2026-02-10T14:32:15Z",
        "entity": "client.admin",
        "command": "ceph config set osd osd_max_backfills 2",
        "event_type": "config",
        "scope": "osd",
        "description": "set osd_max_backfills to 2",
        "source": "audit_channel",
    }

    response = client.post(
        "/api/v1/events",
        json={"events": [event]},
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["accepted"] == 1
    assert data["deduplicated"] == 0


def test_events_deduplication(client):
    event = {
        "cluster_name": "test-cluster",
        "cluster_fsid": "test-fsid-1234",
        "timestamp": "2026-02-10T14:32:15Z",
        "entity": "client.admin",
        "command": "ceph config set osd osd_max_backfills 2",
        "event_type": "config",
        "scope": "osd",
        "description": "set osd_max_backfills to 2",
        "source": "audit_channel",
    }

    # Send same event twice
    response1 = client.post(
        "/api/v1/events",
        json={"events": [event], "agent_hostname": "mon1"},
        headers={"Authorization": "Bearer test-token"},
    )
    assert response1.json()["accepted"] == 1

    response2 = client.post(
        "/api/v1/events",
        json={"events": [event], "agent_hostname": "mon2"},
        headers={"Authorization": "Bearer test-token"},
    )
    assert response2.json()["deduplicated"] == 1
    assert response2.json()["accepted"] == 0


def test_trigger_pr_requires_auth(client):
    response = client.post("/api/v1/trigger-pr", json={})
    assert response.status_code == 401


def test_trigger_dump_requires_auth(client):
    response = client.post("/api/v1/trigger-dump", json={})
    assert response.status_code == 401


# --- Per-cluster auth fixtures and tests ---


@pytest.fixture
def per_cluster_app():
    """No global token, two clusters with distinct per-cluster tokens."""
    with tempfile.TemporaryDirectory() as repo_dir:
        config = ServerConfig(
            server={"host": "0.0.0.0", "port": 8080},
            clusters=[
                {"name": "cluster-a", "fsid": "fsid-aaaa", "auth_token": "tok-a"},
                {"name": "cluster-b", "fsid": "fsid-bbbb", "auth_token": "tok-b"},
            ],
            git={"repo_path": repo_dir},
            pr={"backend": "github", "github": {"token": "dummy", "repo": "dummy/repo"}},
            state_dump={"enabled": False},
        )
        app = create_app(config)
        yield app


@pytest.fixture
def per_cluster_client(per_cluster_app):
    return TestClient(per_cluster_app)


@pytest.fixture
def mixed_auth_app():
    """Global token + one cluster with per-cluster token."""
    with tempfile.TemporaryDirectory() as repo_dir:
        config = ServerConfig(
            server={"host": "0.0.0.0", "port": 8080, "auth_token": "global-tok"},
            clusters=[
                {"name": "cluster-a", "fsid": "fsid-aaaa", "auth_token": "tok-a"},
                {"name": "cluster-b", "fsid": "fsid-bbbb"},
            ],
            git={"repo_path": repo_dir},
            pr={"backend": "github", "github": {"token": "dummy", "repo": "dummy/repo"}},
            state_dump={"enabled": False},
        )
        app = create_app(config)
        yield app


@pytest.fixture
def mixed_auth_client(mixed_auth_app):
    return TestClient(mixed_auth_app)


def _make_event(fsid: str, cluster_name: str = "test") -> dict:
    return {
        "cluster_name": cluster_name,
        "cluster_fsid": fsid,
        "timestamp": "2026-02-10T14:32:15Z",
        "entity": "client.admin",
        "command": "ceph config set osd osd_max_backfills 2",
        "event_type": "config",
        "scope": "osd",
        "description": "set osd_max_backfills to 2",
        "source": "audit_channel",
    }


def test_per_cluster_token_accepted(per_cluster_client):
    """Correct token for correct cluster is accepted."""
    response = per_cluster_client.post(
        "/api/v1/events",
        json={"events": [_make_event("fsid-aaaa", "cluster-a")]},
        headers={"Authorization": "Bearer tok-a"},
    )
    assert response.status_code == 200
    assert response.json()["accepted"] == 1


def test_per_cluster_token_wrong_cluster(per_cluster_client):
    """Token for cluster-a used to push events for cluster-b is rejected."""
    response = per_cluster_client.post(
        "/api/v1/events",
        json={"events": [_make_event("fsid-bbbb", "cluster-b")]},
        headers={"Authorization": "Bearer tok-a"},
    )
    assert response.status_code == 403


def test_unknown_fsid_rejected(per_cluster_client):
    """Event with FSID not in any configured cluster is rejected."""
    response = per_cluster_client.post(
        "/api/v1/events",
        json={"events": [_make_event("fsid-unknown", "no-cluster")]},
        headers={"Authorization": "Bearer tok-a"},
    )
    assert response.status_code == 403


def test_global_token_all_clusters(mixed_auth_client):
    """Global token works for any configured cluster."""
    for fsid, name in [("fsid-aaaa", "cluster-a"), ("fsid-bbbb", "cluster-b")]:
        response = mixed_auth_client.post(
            "/api/v1/events",
            json={"events": [_make_event(fsid, name)]},
            headers={"Authorization": "Bearer global-tok"},
        )
        assert response.status_code == 200, f"Failed for {name}"


def test_per_cluster_token_invalid(per_cluster_client):
    """Completely unknown token is rejected with 401."""
    response = per_cluster_client.post(
        "/api/v1/events",
        json={"events": [_make_event("fsid-aaaa", "cluster-a")]},
        headers={"Authorization": "Bearer bogus-token"},
    )
    assert response.status_code == 401


# --- Read-only command defense-in-depth tests ---


def test_read_only_event_skipped(client):
    """Read-only command (auth ls) should be skipped on the server side."""
    event = {
        "cluster_name": "test-cluster",
        "cluster_fsid": "test-fsid-1234",
        "timestamp": "2026-02-10T14:32:15Z",
        "entity": "client.admin",
        "command": "ceph auth ls",
        "event_type": "auth",
        "scope": "auth",
        "description": "ls auth",
        "source": "audit_channel",
    }
    response = client.post(
        "/api/v1/events",
        json={"events": [event]},
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["accepted"] == 0
    assert data["deduplicated"] == 0
    assert data["skipped"] == 1


def test_read_only_status_skipped(client):
    """Read-only command (ceph status) should be skipped."""
    event = {
        "cluster_name": "test-cluster",
        "cluster_fsid": "test-fsid-1234",
        "timestamp": "2026-02-10T14:32:16Z",
        "entity": "client.admin",
        "command": "ceph status",
        "event_type": "cluster",
        "scope": "cluster",
        "description": "status",
        "source": "audit_channel",
    }
    response = client.post(
        "/api/v1/events",
        json={"events": [event]},
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 200
    assert response.json()["accepted"] == 0
    assert response.json()["deduplicated"] == 0
    assert response.json()["skipped"] == 1


def test_mon_metadata_skipped(client):
    """ceph mon metadata (read-only query) should be skipped on the server side."""
    event = {
        "cluster_name": "test-cluster",
        "cluster_fsid": "test-fsid-1234",
        "timestamp": "2026-02-10T14:32:17Z",
        "entity": "client.admin",
        "command": "ceph mon metadata",
        "event_type": "cluster",
        "scope": "mon",
        "description": "mon metadata",
        "source": "audit_channel",
    }
    response = client.post(
        "/api/v1/events",
        json={"events": [event]},
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 200
    assert response.json()["accepted"] == 0
    assert response.json()["deduplicated"] == 0
    assert response.json()["skipped"] == 1


# --- State dump endpoint tests ---


def test_state_dump_requires_auth(client):
    """State dump endpoint requires authentication."""
    response = client.post(
        "/api/v1/state-dumps",
        json={
            "cluster_name": "test-cluster",
            "cluster_fsid": "test-fsid-1234",
            "timestamp": "2026-02-10T14:32:15Z",
            "data": {},
            "agent_hostname": "mon1",
        },
    )
    assert response.status_code == 401


def test_state_dump_no_changes(client):
    """State dump with empty data should be accepted but not committed."""
    response = client.post(
        "/api/v1/state-dumps",
        json={
            "cluster_name": "test-cluster",
            "cluster_fsid": "test-fsid-1234",
            "timestamp": "2026-02-10T14:32:15Z",
            "data": {},
            "agent_hostname": "mon1",
        },
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["accepted"] is True
    assert data["committed"] is False


def test_state_dump_with_changes(client):
    """State dump with config data should create a commit."""
    import json

    config_dump = json.dumps([
        {"section": "global", "name": "osd_max_backfills", "value": "2", "level": "advanced", "mask": ""},
    ])
    response = client.post(
        "/api/v1/state-dumps",
        json={
            "cluster_name": "test-cluster",
            "cluster_fsid": "test-fsid-1234",
            "timestamp": "2026-02-10T14:32:15Z",
            "data": {"config_dump": config_dump},
            "agent_hostname": "mon1",
        },
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["accepted"] is True
    assert data["committed"] is True


def test_state_dump_unknown_fsid(client):
    """State dump with unknown FSID should be rejected."""
    response = client.post(
        "/api/v1/state-dumps",
        json={
            "cluster_name": "test-cluster",
            "cluster_fsid": "unknown-fsid",
            "timestamp": "2026-02-10T14:32:15Z",
            "data": {},
            "agent_hostname": "mon1",
        },
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 403


def test_state_dump_idempotent(client):
    """Sending the same state dump twice should not create a second commit."""
    import json

    config_dump = json.dumps([
        {"section": "osd", "name": "osd_scrub_begin_hour", "value": "22", "level": "advanced", "mask": ""},
    ])
    payload = {
        "cluster_name": "test-cluster",
        "cluster_fsid": "test-fsid-1234",
        "timestamp": "2026-02-10T14:32:15Z",
        "data": {"config_dump": config_dump},
        "agent_hostname": "mon1",
    }

    # First dump creates a commit
    r1 = client.post(
        "/api/v1/state-dumps",
        json=payload,
        headers={"Authorization": "Bearer test-token"},
    )
    assert r1.json()["committed"] is True

    # Second identical dump should not commit
    r2 = client.post(
        "/api/v1/state-dumps",
        json=payload,
        headers={"Authorization": "Bearer test-token"},
    )
    assert r2.json()["accepted"] is True
    assert r2.json()["committed"] is False
