"""Tests for the event sender with retry and queue."""

import json
import os
import tempfile
from datetime import datetime, timezone

import pytest

from ceph_gitops_agent.models import CephEvent

from ceph_gitops_agent.sender import EventSender


def _make_event(**kwargs) -> CephEvent:
    defaults = {
        "cluster_name": "test",
        "cluster_fsid": "test-fsid",
        "timestamp": datetime(2026, 2, 10, 14, 0, 0, tzinfo=timezone.utc),
        "entity": "client.admin",
        "command": "ceph config set osd osd_max_backfills 2",
        "event_type": "config",
        "scope": "osd",
        "description": "test event",
    }
    defaults.update(kwargs)
    return CephEvent(**defaults)


@pytest.fixture
def queue_dir():
    with tempfile.TemporaryDirectory() as d:
        yield d


@pytest.mark.asyncio
async def test_enqueue_on_failure(queue_dir):
    sender = EventSender(
        server_url="https://unreachable:8080",
        token="test",
        retry_max=1,
        retry_backoff_seconds=0,
        queue_path=queue_dir,
    )

    event = _make_event()
    sender._enqueue([event])

    # Verify file was written
    files = list(os.listdir(queue_dir))
    assert len(files) == 1
    assert files[0].startswith("events_")
    assert files[0].endswith(".json")

    # Verify content
    data = json.loads(open(os.path.join(queue_dir, files[0])).read())
    assert len(data) == 1
    assert data[0]["entity"] == "client.admin"


@pytest.mark.asyncio
async def test_queue_size_limit(queue_dir):
    sender = EventSender(
        server_url="https://server:8080",
        token="test",
        queue_path=queue_dir,
        queue_max_size_mb=0,  # 0 MB limit = always exceeds
    )

    event = _make_event()
    # Write a file to exceed the 0MB limit
    with open(os.path.join(queue_dir, "dummy.json"), "w") as f:
        f.write("x" * 100)

    sender._enqueue([event])

    # Should not have written a new file (beyond the dummy)
    files = [f for f in os.listdir(queue_dir) if f.startswith("events_")]
    assert len(files) == 0
