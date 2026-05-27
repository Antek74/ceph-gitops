"""Security-focused tests for ceph-gitops server (fix-0.9.13-security)."""

from __future__ import annotations

import json
import tempfile

import pytest
from fastapi.testclient import TestClient

from ceph_gitops_server._validation import (
    redact_for_log,
    sanitize_commit_field,
    validate_section_name,
)
from ceph_gitops_server.config import ServerConfig
from ceph_gitops_server.dedup import EventDeduplicator
from ceph_gitops_server.main import create_app
from ceph_gitops_server.models import CephEvent, EventBatch
from ceph_gitops_server.rate_limit import TokenRateLimiter


# ── H1: Section name validation ──────────────────────────────────────────────


class TestSectionNameValidation:
    """validate_section_name must reject path-traversal and invalid names."""

    @pytest.mark.parametrize("name", ["global", "osd", "mon", "client", "mds"])
    def test_valid_simple_sections(self, name):
        assert validate_section_name(name) is True

    @pytest.mark.parametrize("name", ["mon.a", "osd.0", "client.rgw.zone1"])
    def test_valid_daemon_sections(self, name):
        assert validate_section_name(name) is True

    @pytest.mark.parametrize("name", [
        "../../etc/passwd",
        "../foo",
        "/etc/passwd",
        "foo/bar",
        "foo\\bar",
        "",
        "\x00",
        "a\x00b",
        ".hidden",
        "a" * 65,  # too long
    ])
    def test_reject_dangerous_names(self, name):
        assert validate_section_name(name) is False

    def test_path_traversal_in_state_dump(self):
        """H1 regression: crafted section must NOT write outside repo."""
        with tempfile.TemporaryDirectory() as repo_dir:
            config = ServerConfig(
                server={"host": "0.0.0.0", "port": 8080, "auth_token": "t"},
                clusters=[{"name": "dev", "fsid": "fsid-1"}],
                git={"repo_path": repo_dir},
                pr={"backend": "github", "github": {"token": "x", "repo": "x/x"}},
                state_dump={"enabled": True},
            )
            app = create_app(config)
            client = TestClient(app)

            evil_config = json.dumps([{
                "section": "../../etc/evil",
                "name": "x",
                "value": "1",
                "level": "advanced",
                "mask": "",
            }])
            response = client.post(
                "/api/v1/state-dumps",
                json={
                    "cluster_name": "dev",
                    "cluster_fsid": "fsid-1",
                    "timestamp": "2026-04-10T00:00:00Z",
                    "data": {"config_dump": evil_config},
                    "agent_hostname": "mon1",
                },
                headers={"Authorization": "Bearer t"},
            )
            assert response.status_code == 200
            # The evil file must NOT exist anywhere
            import pathlib
            hits = list(pathlib.Path(repo_dir).rglob("evil*"))
            assert hits == [], f"Path traversal succeeded: {hits}"


# ── H2: Pydantic field limits ────────────────────────────────────────────────


class TestFieldLimits:
    """CephEvent and EventBatch must reject oversized inputs."""

    def test_command_too_long(self):
        with pytest.raises(Exception):
            CephEvent(
                cluster_name="c",
                cluster_fsid="f",
                timestamp="2026-01-01T00:00:00Z",
                entity="client.admin",
                command="x" * 20000,
                event_type="config",
            )

    def test_batch_too_many_events(self):
        event = CephEvent(
            cluster_name="c",
            cluster_fsid="f",
            timestamp="2026-01-01T00:00:00Z",
            entity="client.admin",
            command="ceph config set osd foo bar",
            event_type="config",
        )
        with pytest.raises(Exception):
            EventBatch(events=[event] * 1001)

    def test_valid_event_passes(self):
        event = CephEvent(
            cluster_name="test-cluster",
            cluster_fsid="f" * 36,
            timestamp="2026-01-01T00:00:00Z",
            entity="client.admin",
            command="ceph config set osd osd_max_backfills 2",
            event_type="config",
        )
        assert event.command == "ceph config set osd osd_max_backfills 2"


# ── H3: Log redaction ────────────────────────────────────────────────────────


class TestLogRedaction:

    def test_newlines_stripped(self):
        result = redact_for_log("line1\nline2\r\nline3")
        assert "\n" not in result
        assert "\r" not in result

    def test_secrets_redacted(self):
        result = redact_for_log("ceph config set client rgw_keystone_admin_password s3cr3t")
        assert "s3cr3t" not in result
        assert "***" in result

    def test_token_redacted(self):
        result = redact_for_log("set auth_key abc123def")
        assert "abc123def" not in result
        assert "***" in result

    def test_truncation(self):
        result = redact_for_log("x" * 1000)
        assert len(result) <= 512
        assert result.endswith("...")

    def test_normal_command_unchanged(self):
        cmd = "ceph config set osd osd_max_backfills 2"
        assert redact_for_log(cmd) == cmd


# ── H4: Commit-message trailer sanitization ──────────────────────────────────


class TestCommitFieldSanitization:

    def test_trailer_escaped(self):
        text = "set something\nSigned-off-by: evil@example.com"
        result = sanitize_commit_field(text)
        # No line should start with the raw trailer (git would parse it)
        for line in result.splitlines():
            assert not line.startswith("Signed-off-by:"), f"Unescaped trailer: {line}"
        # The trailer should be prefixed with "> "
        assert "> Signed-off-by: evil@example.com" in result

    def test_co_authored_by_escaped(self):
        text = "cmd\nCo-Authored-By: fake@example.com"
        result = sanitize_commit_field(text)
        assert "> Co-Authored-By:" in result

    def test_newlines_preserved(self):
        text = "line1\nline2\nline3"
        result = sanitize_commit_field(text)
        assert result.count("\n") == 2

    def test_nul_stripped(self):
        result = sanitize_commit_field("hello\x00world")
        assert "\x00" not in result

    def test_truncation(self):
        result = sanitize_commit_field("x" * 5000, max_length=100)
        assert len(result) <= 100


# ── M2: Constant-time token compare ──────────────────────────────────────────


class TestConstantTimeAuth:

    def test_wrong_token_rejected(self):
        with tempfile.TemporaryDirectory() as repo_dir:
            config = ServerConfig(
                server={"host": "0.0.0.0", "port": 8080, "auth_token": "correct"},
                clusters=[{"name": "c", "fsid": "f"}],
                git={"repo_path": repo_dir},
                pr={"backend": "github", "github": {"token": "x", "repo": "x/x"}},
                state_dump={"enabled": True},
            )
            app = create_app(config)
            client = TestClient(app)

            # Partially matching token (shares prefix) must still fail
            response = client.post(
                "/api/v1/events",
                json={"events": []},
                headers={"Authorization": "Bearer correc"},
            )
            assert response.status_code == 401


# ── M4: Rate limiter ─────────────────────────────────────────────────────────


class TestRateLimiter:

    def test_within_limit(self):
        limiter = TokenRateLimiter(events_per_minute=10)
        assert limiter.check("tok", 5) is True
        assert limiter.check("tok", 5) is True

    def test_exceeds_limit(self):
        limiter = TokenRateLimiter(events_per_minute=10)
        assert limiter.check("tok", 10) is True
        assert limiter.check("tok", 1) is False

    def test_different_tokens_independent(self):
        limiter = TokenRateLimiter(events_per_minute=5)
        assert limiter.check("a", 5) is True
        assert limiter.check("b", 5) is True
        assert limiter.check("a", 1) is False
        assert limiter.check("b", 1) is False


# ── M5: Dedup cache hard cap ─────────────────────────────────────────────────


class TestDedupCap:

    def test_cap_prevents_unbounded_growth(self):
        dedup = EventDeduplicator(window_seconds=5, max_entries=100)
        for i in range(200):
            event = CephEvent(
                cluster_name="c",
                cluster_fsid="f",
                timestamp=f"2026-01-01T00:00:{i % 60:02d}Z",
                entity="client.admin",
                command=f"ceph config set osd key{i} val{i}",
                event_type="config",
            )
            dedup.is_duplicate(event)
        assert dedup.stats()["tracked_keys"] <= 100


# ── M1: /status auth and /health shape ───────────────────────────────────────


class TestHealthEndpointShape:

    def test_health_does_not_leak_fsids(self):
        with tempfile.TemporaryDirectory() as repo_dir:
            config = ServerConfig(
                server={"host": "0.0.0.0", "port": 8080, "auth_token": "t"},
                clusters=[{"name": "secret-cluster", "fsid": "secret-fsid-1234"}],
                git={"repo_path": repo_dir},
                pr={"backend": "github", "github": {"token": "x", "repo": "x/x"}},
                state_dump={"enabled": True},
            )
            app = create_app(config)
            client = TestClient(app)

            response = client.get("/api/v1/health")
            assert response.status_code == 200
            body = response.text
            assert "secret-fsid-1234" not in body
            assert "secret-cluster" not in body
            data = response.json()
            assert set(data.keys()) == {"status", "version", "uptime_seconds", "details"}
