"""Tests for the audit log parser."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from ceph_gitops_agent.main import _build_config_event_from_log, _extract_config_name
from ceph_gitops_agent.parser import _classify_command, parse_audit_line, parse_mon_log_line


SAMPLE_AUDIT_LINES = [
    # Standard audit channel output
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 123 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "config set", "who": "osd", "name": "osd_max_backfills", "value": "2"}] '
        ": finished",
        {
            "entity": "client.admin",
            "event_type": "config",
            "scope": "osd",
            "command": "ceph config set osd osd_max_backfills 2",
        },
    ),
    # Config rm
    (
        "2026-02-10T15:00:00.000000+0000 mon.b (audit) 456 : audit "
        "[INF] from='client.67890 5.6.7.8:0/67890' "
        "entity='client.john' "
        'cmd=[{"prefix": "config rm", "who": "global", "name": "osd_scrub_begin_hour"}] '
        ": finished",
        {
            "entity": "client.john",
            "event_type": "config",
            "scope": "global",
        },
    ),
    # Pool create
    (
        "2026-02-10T16:00:00.000000+0000 mon.a (audit) 789 : audit "
        "[INF] from='client.11111 1.2.3.4:0/11111' "
        "entity='client.admin' "
        'cmd=[{"prefix": "osd pool create", "pool": "rbd-mirror", "pg_num": "128"}] '
        ": finished",
        {
            "entity": "client.admin",
            "event_type": "pool",
            "scope": "pool/rbd-mirror",
        },
    ),
    # Auth add
    (
        "2026-02-10T17:00:00.000000+0000 mon.a (audit) 101 : audit "
        "[INF] from='client.22222 1.2.3.4:0/22222' "
        "entity='client.admin' "
        'cmd=[{"prefix": "auth add", "entity": "client.newuser"}] '
        ": finished",
        {
            "entity": "client.admin",
            "event_type": "auth",
        },
    ),
]


def test_parse_config_set():
    line, expected = SAMPLE_AUDIT_LINES[0]
    event = parse_audit_line(line, "test-cluster", "test-fsid-1234")

    assert event is not None
    assert event.entity == expected["entity"]
    assert event.event_type == expected["event_type"]
    assert event.scope == expected["scope"]
    assert event.command == expected["command"]
    assert event.cluster_name == "test-cluster"
    assert event.cluster_fsid == "test-fsid-1234"
    assert event.timestamp.year == 2026


def test_parse_config_rm():
    line, expected = SAMPLE_AUDIT_LINES[1]
    event = parse_audit_line(line, "test-cluster", "test-fsid-1234")

    assert event is not None
    assert event.entity == expected["entity"]
    assert event.event_type == expected["event_type"]
    assert event.scope == expected["scope"]


def test_parse_pool_create():
    line, expected = SAMPLE_AUDIT_LINES[2]
    event = parse_audit_line(line, "test-cluster", "test-fsid-1234")

    assert event is not None
    assert event.entity == expected["entity"]
    assert event.event_type == expected["event_type"]
    assert event.scope == expected["scope"]


def test_parse_auth_add_filtered():
    """auth add is not in the allowlist, so it should be filtered out."""
    line, _expected = SAMPLE_AUDIT_LINES[3]
    event = parse_audit_line(line, "test-cluster", "test-fsid-1234")

    assert event is None


def test_parse_non_audit_line():
    event = parse_audit_line("some random log line", "test", "fsid")
    assert event is None


def test_parse_empty_line():
    event = parse_audit_line("", "test", "fsid")
    assert event is None


def test_parse_sets_source_and_hostname():
    line = SAMPLE_AUDIT_LINES[0][0]
    event = parse_audit_line(
        line, "test", "fsid",
        source="journal",
        agent_hostname="mon1.example.com",
    )

    assert event is not None
    assert event.source == "journal"
    assert event.agent_hostname == "mon1.example.com"


# --- Read-only command filtering tests ---

READ_ONLY_AUDIT_LINES = [
    # auth ls (read-only)
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 123 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "auth ls"}] '
        ": finished"
    ),
    # status (read-only)
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 124 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "status"}] '
        ": finished"
    ),
    # osd pool ls (read-only)
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 125 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "osd pool ls"}] '
        ": finished"
    ),
    # config dump (read-only)
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 126 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "config dump"}] '
        ": finished"
    ),
    # osd dump (read-only)
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 127 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "osd dump"}] '
        ": finished"
    ),
    # config show (read-only)
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 128 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "config show", "who": "osd.0"}] '
        ": finished"
    ),
    # osd tree (read-only)
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 129 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "osd tree"}] '
        ": finished"
    ),
    # config get (read-only)
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 130 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "config get", "who": "osd", "name": "osd_max_backfills"}] '
        ": finished"
    ),
    # df (read-only)
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 131 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "df"}] '
        ": finished"
    ),
    # versions (read-only)
    (
        "2026-02-10T14:32:15.123456+0000 mon.a (audit) 132 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "versions"}] '
        ": finished"
    ),
]


def test_read_only_auth_ls_filtered():
    event = parse_audit_line(READ_ONLY_AUDIT_LINES[0], "test", "fsid")
    assert event is None


def test_read_only_status_filtered():
    event = parse_audit_line(READ_ONLY_AUDIT_LINES[1], "test", "fsid")
    assert event is None


def test_read_only_osd_pool_ls_filtered():
    event = parse_audit_line(READ_ONLY_AUDIT_LINES[2], "test", "fsid")
    assert event is None


def test_read_only_config_dump_filtered():
    event = parse_audit_line(READ_ONLY_AUDIT_LINES[3], "test", "fsid")
    assert event is None


def test_read_only_osd_dump_filtered():
    event = parse_audit_line(READ_ONLY_AUDIT_LINES[4], "test", "fsid")
    assert event is None


def test_read_only_config_show_filtered():
    event = parse_audit_line(READ_ONLY_AUDIT_LINES[5], "test", "fsid")
    assert event is None


def test_read_only_osd_tree_filtered():
    event = parse_audit_line(READ_ONLY_AUDIT_LINES[6], "test", "fsid")
    assert event is None


def test_read_only_config_get_filtered():
    event = parse_audit_line(READ_ONLY_AUDIT_LINES[7], "test", "fsid")
    assert event is None


def test_read_only_df_filtered():
    event = parse_audit_line(READ_ONLY_AUDIT_LINES[8], "test", "fsid")
    assert event is None


def test_read_only_versions_filtered():
    event = parse_audit_line(READ_ONLY_AUDIT_LINES[9], "test", "fsid")
    assert event is None


def test_write_command_not_filtered():
    """Ensure config set (a write command) is NOT filtered."""
    line = SAMPLE_AUDIT_LINES[0][0]
    event = parse_audit_line(line, "test-cluster", "test-fsid-1234")
    assert event is not None
    assert event.event_type == "config"


# --- Mon log parser tests ---

SAMPLE_MON_LOG_LINES = [
    # config set
    (
        "2026-03-04T12:10:41.402+0000 7fd5d8264640  0 mon.ceph-mon-a@0(leader) e5 "
        "handle_command mon_command([{prefix=config set, name=rgw_enable_static_website, "
        "who=client.rgw, value=true}] v 0)",
        {
            "event_type": "config",
            "scope": "client.rgw",
            "command": "ceph config set rgw_enable_static_website client.rgw true",
        },
    ),
    # pool create
    (
        "2026-03-04T13:00:00.000+0000 7fd5d8264640  0 mon.host@0(leader) e5 "
        "handle_command mon_command([{prefix=osd pool create, pool=test-pool, pg_num=128}] v 0)",
        {
            "event_type": "pool",
            "scope": "pool/test-pool",
        },
    ),
    # auth add
    (
        "2026-03-04T14:00:00.000+0000 7fd5d8264640  0 mon.host@0(leader) e5 "
        "handle_command mon_command([{prefix=auth add, entity=client.newuser}] v 0)",
        {
            "event_type": "auth",
        },
    ),
]


def test_mon_log_parse_config_set():
    line, expected = SAMPLE_MON_LOG_LINES[0]
    event = parse_mon_log_line(line, "test-cluster", "test-fsid")

    assert event is not None
    assert event.event_type == expected["event_type"]
    assert event.scope == expected["scope"]
    assert event.command == expected["command"]
    assert event.cluster_name == "test-cluster"
    assert event.cluster_fsid == "test-fsid"
    assert event.entity == "unknown"
    assert event.timestamp.year == 2026


def test_mon_log_parse_pool_create():
    line, expected = SAMPLE_MON_LOG_LINES[1]
    event = parse_mon_log_line(line, "test-cluster", "test-fsid")

    assert event is not None
    assert event.event_type == expected["event_type"]
    assert event.scope == expected["scope"]


def test_mon_log_parse_auth_add_filtered():
    """auth add is not in the allowlist, so it should be filtered out."""
    line, _expected = SAMPLE_MON_LOG_LINES[2]
    event = parse_mon_log_line(line, "test-cluster", "test-fsid")

    assert event is None


def test_mon_log_non_matching_line():
    event = parse_mon_log_line("some random log line without handle_command", "test", "fsid")
    assert event is None


def test_mon_log_read_only_filtered():
    """Read-only commands in mon log format should be filtered out."""
    line = (
        "2026-03-04T12:10:41.402+0000 7fd5d8264640  0 mon.host@0(leader) e5 "
        "handle_command mon_command([{prefix=config dump}] v 0)"
    )
    event = parse_mon_log_line(line, "test", "fsid")
    assert event is None


def test_mon_log_entity_is_unknown():
    """Mon log entries do not contain entity info — should default to 'unknown'."""
    line, _ = SAMPLE_MON_LOG_LINES[0]
    event = parse_mon_log_line(line, "test", "fsid")
    assert event is not None
    assert event.entity == "unknown"


def test_mon_log_journal_format_no_timestamp():
    """Journal output may strip the timestamp prefix — should still parse."""
    line = (
        "mon.host@0(leader) e5 "
        "handle_command mon_command([{prefix=config set, name=osd_max_backfills, "
        "who=osd, value=2}] v 0)"
    )
    event = parse_mon_log_line(line, "test-cluster", "test-fsid")

    assert event is not None
    assert event.event_type == "config"
    assert event.command == "ceph config set osd_max_backfills osd 2"
    # Timestamp should be set to current time (UTC)
    assert event.timestamp.tzinfo is not None


def test_mon_log_sets_source_and_hostname():
    line, _ = SAMPLE_MON_LOG_LINES[0]
    event = parse_mon_log_line(
        line, "test", "fsid",
        source="mon_log_file",
        agent_hostname="mon1.example.com",
    )
    assert event is not None
    assert event.source == "mon_log_file"
    assert event.agent_hostname == "mon1.example.com"


def test_mon_log_json_format_config_rm():
    """Mon log JSON format (e.g. config rm) should be parsed correctly."""
    line = (
        '2026-03-04T15:11:45.033+0000 7fd5d8264640  0 mon.host@0(leader) e5 '
        'handle_command mon_command({"prefix": "config rm", '
        '"who": "client.rgw", "name": "rgw_enable_static_website"} v 0)'
    )
    event = parse_mon_log_line(line, "test-cluster", "test-fsid")

    assert event is not None
    assert event.event_type == "config"
    assert event.scope == "client.rgw"
    assert "config rm" in event.command
    assert "rgw_enable_static_website" in event.command
    assert event.entity == "unknown"


def test_mon_log_json_format_read_only_filtered():
    """JSON-format read-only commands should also be filtered."""
    line = (
        '2026-03-04T15:10:49.289+0000 7fd5d8264640  0 mon.host@0(leader) e5 '
        'handle_command mon_command({"prefix": "mon dump", "format": "json"} v 0)'
    )
    event = parse_mon_log_line(line, "test", "fsid")
    assert event is None


def test_mon_log_config_log_filtered():
    """config log command (used internally for enrichment) should be filtered."""
    line = (
        '2026-03-04T15:10:49.289+0000 7fd5d8264640  0 mon.host@0(leader) e5 '
        'handle_command mon_command({"prefix": "config log", "format": "json"} v 0)'
    )
    event = parse_mon_log_line(line, "test", "fsid")
    assert event is None


# --- _classify_command unit tests ---


def test_classify_command_config_set():
    assert _classify_command("config set") == "config"


def test_classify_command_osd_pool_create():
    assert _classify_command("osd pool create") == "pool"


def test_classify_command_auth_add_filtered():
    """auth add is not in the allowlist."""
    assert _classify_command("auth add") is None


def test_classify_command_unknown_returns_none():
    assert _classify_command("mon metadata") is None


def test_classify_command_status_returns_none():
    assert _classify_command("status") is None


def test_classify_command_df_returns_none():
    assert _classify_command("df") is None


def test_classify_command_osd_dump_returns_none():
    """osd dump is read-only; only 'osd set', 'osd in', etc. are writes."""
    assert _classify_command("osd dump") is None


def test_classify_command_auth_ls_returns_none():
    assert _classify_command("auth ls") is None


# --- mon metadata filtering tests ---


def test_mon_metadata_audit_filtered():
    """ceph mon metadata (read-only query) should be filtered out in audit parser."""
    line = (
        "2026-03-04T12:10:41.402+0000 mon.a (audit) 123 : audit "
        "[INF] from='client.12345 1.2.3.4:0/12345' "
        "entity='client.admin' "
        'cmd=[{"prefix": "mon metadata"}] '
        ": finished"
    )
    event = parse_audit_line(line, "test", "fsid")
    assert event is None


def test_mon_metadata_mon_log_filtered():
    """ceph mon metadata (read-only query) should be filtered out in mon_log parser."""
    line = (
        "2026-03-04T12:10:41.402+0000 7fd5d8264640  0 mon.host@0(leader) e5 "
        'handle_command mon_command({"prefix": "mon metadata"} v 0)'
    )
    event = parse_mon_log_line(line, "test", "fsid")
    assert event is None


def test_mon_metadata_bracket_format_filtered():
    """mon metadata in bracket format should also be filtered."""
    line = (
        "2026-03-04T12:10:41.402+0000 7fd5d8264640  0 mon.host@0(leader) e5 "
        "handle_command mon_command([{prefix=mon metadata}] v 0)"
    )
    event = parse_mon_log_line(line, "test", "fsid")
    assert event is None


# --- Config log enrichment tests ---


def test_extract_config_name_set():
    assert _extract_config_name("ceph config set rgw_enable_static_website") == "rgw_enable_static_website"


def test_extract_config_name_rm():
    assert _extract_config_name("ceph config rm rgw_enable_static_website client.rgw") == "rgw_enable_static_website"


def test_extract_config_name_no_match():
    assert _extract_config_name("ceph osd pool create test") == ""


SAMPLE_CONFIG_LOG_JSON = json.dumps([
    {
        "version": 31,
        "timestamp": "2026-03-04T15:17:59.348694+0000",
        "name": "",
        "changes": [
            {
                "name": "client.rgw/rgw_enable_static_website",
                "new_value": "true",
            }
        ],
    },
    {
        "version": 30,
        "timestamp": "2026-03-04T15:16:08.068019+0000",
        "name": "",
        "changes": [
            {
                "name": "client.rgw/rgw_enable_static_website",
                "previous_value": "true",
            }
        ],
    },
])


async def _mock_subprocess(stdout_data: str, returncode: int = 0):
    """Create a mock for asyncio.create_subprocess_exec."""
    mock_proc = AsyncMock()
    mock_proc.communicate.return_value = (stdout_data.encode(), b"")
    mock_proc.returncode = returncode
    return mock_proc


async def test_config_log_enrichment_set():
    """Config set should be enriched with who and value from config log."""
    ts = datetime(2026, 3, 4, 15, 17, 59, 348694, tzinfo=timezone.utc)

    with patch("ceph_gitops_agent.main.asyncio.create_subprocess_exec") as mock_shell:
        mock_shell.return_value = await _mock_subprocess(SAMPLE_CONFIG_LOG_JSON)

        event = await _build_config_event_from_log(
            event_timestamp=ts,
            config_name="rgw_enable_static_website",
            cluster_name="test-cluster",
            cluster_fsid="test-fsid",
            ceph_cmd_prefix="",
            source="mon_log_file",
            agent_hostname="mon1",
        )

    assert event is not None
    assert event.event_type == "config"
    assert event.scope == "client.rgw"
    assert event.command == "ceph config set client.rgw rgw_enable_static_website true"
    assert event.description == "set rgw_enable_static_website to true for client.rgw"
    assert event.entity == "unknown"


async def test_config_log_enrichment_rm():
    """Config rm should be enriched with who from config log."""
    ts = datetime(2026, 3, 4, 15, 16, 8, 68019, tzinfo=timezone.utc)

    with patch("ceph_gitops_agent.main.asyncio.create_subprocess_exec") as mock_shell:
        mock_shell.return_value = await _mock_subprocess(SAMPLE_CONFIG_LOG_JSON)

        event = await _build_config_event_from_log(
            event_timestamp=ts,
            config_name="rgw_enable_static_website",
            cluster_name="test-cluster",
            cluster_fsid="test-fsid",
            ceph_cmd_prefix="",
            source="mon_log_file",
            agent_hostname="mon1",
        )

    assert event is not None
    assert event.event_type == "config"
    assert event.scope == "client.rgw"
    assert event.command == "ceph config rm client.rgw rgw_enable_static_website"
    assert event.description == "remove rgw_enable_static_website for client.rgw"


async def test_config_log_enrichment_no_match():
    """No matching entry in config log should return None."""
    ts = datetime(2026, 3, 4, 12, 0, 0, tzinfo=timezone.utc)  # Far from any entry

    with patch("ceph_gitops_agent.main.asyncio.create_subprocess_exec") as mock_shell:
        mock_shell.return_value = await _mock_subprocess(SAMPLE_CONFIG_LOG_JSON)

        event = await _build_config_event_from_log(
            event_timestamp=ts,
            config_name="rgw_enable_static_website",
            cluster_name="test",
            cluster_fsid="fsid",
            ceph_cmd_prefix="",
            source="mon_log_file",
            agent_hostname="mon1",
        )

    assert event is None


async def test_config_log_enrichment_subprocess_failure():
    """Subprocess failure should return None."""
    ts = datetime(2026, 3, 4, 15, 17, 59, tzinfo=timezone.utc)

    # Clear the TTL cache so the subprocess is actually called
    import ceph_gitops_agent.main as _agent_main
    _agent_main._config_log_cache = None

    with patch("ceph_gitops_agent.main.asyncio.create_subprocess_exec") as mock_shell:
        mock_shell.return_value = await _mock_subprocess("", returncode=1)

        event = await _build_config_event_from_log(
            event_timestamp=ts,
            config_name="rgw_enable_static_website",
            cluster_name="test",
            cluster_fsid="fsid",
            ceph_cmd_prefix="",
            source="mon_log_file",
            agent_hostname="mon1",
        )

    assert event is None


# --- Boolean flag capture tests ---


def test_audit_bool_flag_captured():
    """Boolean true params should appear as --flag-name in the reconstructed command."""
    line = (
        "2026-03-10T19:48:06.456+0000 mon.a (audit) 2062 : audit "
        "[INF] from='client.? 192.168.100.16:0/1681465192' "
        "entity='client.admin' "
        'cmd=[{"prefix": "osd pool rm", "pool": "tmp", "pool2": "tmp", '
        '"yes_i_really_really_mean_it": true}] '
        ": finished"
    )
    event = parse_audit_line(line, "test-cluster", "test-fsid")

    assert event is not None
    assert "--yes-i-really-really-mean-it" in event.command
    assert event.command == "ceph osd pool rm tmp tmp --yes-i-really-really-mean-it"


def test_audit_bool_false_not_appended():
    """Boolean false params should NOT appear as flags."""
    line = (
        "2026-03-10T19:48:06.456+0000 mon.a (audit) 2062 : audit "
        "[INF] from='client.? 192.168.100.16:0/1681465192' "
        "entity='client.admin' "
        'cmd=[{"prefix": "osd pool rm", "pool": "tmp", "pool2": "tmp", '
        '"yes_i_really_really_mean_it": false}] '
        ": finished"
    )
    event = parse_audit_line(line, "test-cluster", "test-fsid")

    assert event is not None
    assert "--yes-i-really-really-mean-it" not in event.command


def test_mon_log_json_bool_flag_captured():
    """Boolean true params in mon log JSON format should appear as --flag-name."""
    line = (
        '2026-03-10T19:48:06.140+0000 7f365a2e5640  0 mon.host@0(leader) e5 '
        'handle_command mon_command({"prefix": "osd pool rm", "pool": "tmp", '
        '"pool2": "tmp", "yes_i_really_really_mean_it": true} v 0)'
    )
    event = parse_mon_log_line(line, "test-cluster", "test-fsid")

    assert event is not None
    assert "--yes-i-really-really-mean-it" in event.command


# --- dispatch/finished filtering tests ---


def test_audit_dispatch_filtered():
    """Dispatch-only audit lines should be filtered out (may be failed commands)."""
    line = (
        "2026-03-10T19:47:53.560+0000 mon.a (audit) 2060 : audit "
        "[INF] from='client.? 192.168.100.16:0/3809221789' "
        "entity='client.admin' "
        'cmd=[{"prefix": "osd pool rm", "pool": "tmp"}] '
        ": dispatch"
    )
    event = parse_audit_line(line, "test-cluster", "test-fsid")
    assert event is None


def test_audit_finished_accepted():
    """Finished audit lines should be accepted (successful commands)."""
    line = (
        "2026-03-10T19:48:06.456+0000 mon.a (audit) 2062 : audit "
        "[INF] from='client.? 192.168.100.16:0/1681465192' "
        "entity='client.admin' "
        'cmd=[{"prefix": "osd pool rm", "pool": "tmp", "pool2": "tmp", '
        '"yes_i_really_really_mean_it": true}] '
        ": finished"
    )
    event = parse_audit_line(line, "test-cluster", "test-fsid")
    assert event is not None
    assert event.event_type == "pool"
