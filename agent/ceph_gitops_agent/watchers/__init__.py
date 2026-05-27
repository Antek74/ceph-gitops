"""Watcher backends for detecting Ceph configuration changes."""

from .audit_channel import AuditChannelWatcher
from .base import BaseWatcher
from .container_log import ContainerLogWatcher
from .journal import JournalWatcher
from .log_file import LogFileWatcher
from .mon_log import MonLogFileWatcher, MonLogJournalWatcher

WATCHER_MAP: dict[str, type[BaseWatcher]] = {
    "audit_channel": AuditChannelWatcher,
    "container_log": ContainerLogWatcher,
    "log_file": LogFileWatcher,
    "journal": JournalWatcher,
    "mon_log_file": MonLogFileWatcher,
    "mon_log_journal": MonLogJournalWatcher,
}


def create_watcher(watcher_type: str, **kwargs) -> BaseWatcher:
    """Factory function to create a watcher by type."""
    cls = WATCHER_MAP.get(watcher_type)
    if cls is None:
        raise ValueError(f"Unknown watcher type: {watcher_type!r}. Must be one of {list(WATCHER_MAP)}")
    return cls(**kwargs)
