"""Tests for event deduplication."""

from datetime import datetime, timezone

from ceph_gitops_server.models import CephEvent

from ceph_gitops_server.dedup import EventDeduplicator


def _make_event(
    timestamp: datetime | None = None,
    command: str = "ceph config set osd osd_max_backfills 2",
    cluster_fsid: str = "fsid-1234",
) -> CephEvent:
    return CephEvent(
        cluster_name="test",
        cluster_fsid=cluster_fsid,
        timestamp=timestamp or datetime(2026, 2, 10, 14, 0, 0, tzinfo=timezone.utc),
        entity="client.admin",
        command=command,
        event_type="config",
        scope="osd",
    )


def test_first_event_not_duplicate():
    dedup = EventDeduplicator(window_seconds=5)
    event = _make_event()
    assert not dedup.is_duplicate(event)


def test_same_event_is_duplicate():
    dedup = EventDeduplicator(window_seconds=5)
    event = _make_event()

    assert not dedup.is_duplicate(event)
    assert dedup.is_duplicate(event)  # Second time is a duplicate


def test_different_command_not_duplicate():
    dedup = EventDeduplicator(window_seconds=5)
    event1 = _make_event(command="ceph config set osd osd_max_backfills 2")
    event2 = _make_event(command="ceph config set osd osd_max_backfills 4")

    assert not dedup.is_duplicate(event1)
    assert not dedup.is_duplicate(event2)


def test_different_cluster_not_duplicate():
    dedup = EventDeduplicator(window_seconds=5)
    event1 = _make_event(cluster_fsid="fsid-aaa")
    event2 = _make_event(cluster_fsid="fsid-bbb")

    assert not dedup.is_duplicate(event1)
    assert not dedup.is_duplicate(event2)


def test_different_time_window_not_duplicate():
    dedup = EventDeduplicator(window_seconds=5)
    # Events 10 seconds apart should be in different windows
    event1 = _make_event(
        timestamp=datetime(2026, 2, 10, 14, 0, 0, tzinfo=timezone.utc)
    )
    event2 = _make_event(
        timestamp=datetime(2026, 2, 10, 14, 0, 10, tzinfo=timezone.utc)
    )

    assert not dedup.is_duplicate(event1)
    assert not dedup.is_duplicate(event2)


def test_same_time_window_from_different_agents():
    """Two agents reporting the same event within the window should deduplicate."""
    dedup = EventDeduplicator(window_seconds=5)

    # Same command, same timestamp, different agent hostnames
    event1 = _make_event()
    event1.agent_hostname = "mon1"

    event2 = _make_event()
    event2.agent_hostname = "mon2"

    assert not dedup.is_duplicate(event1)
    assert dedup.is_duplicate(event2)  # Same dedup key, different agent


def test_stats():
    dedup = EventDeduplicator(window_seconds=5)
    assert dedup.stats() == {"tracked_keys": 0}

    dedup.is_duplicate(_make_event())
    assert dedup.stats() == {"tracked_keys": 1}
