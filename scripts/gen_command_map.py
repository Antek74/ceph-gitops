#!/usr/bin/env python3
"""Generate COMMAND_TYPE_MAP from Ceph command descriptions.

Usage:
    ceph tell mon.$(hostname) get_command_descriptions -f json | python3 scripts/gen_command_map.py

Outputs Python code ready to paste into constants.py.
"""

import json
import sys
from datetime import date

# Subsystem classification by command prefix
SUBSYSTEM_RULES = [
    ("config ", "config"),
    ("osd crush", "crush"),
    ("osd pool", "pool"),
    ("osd erasure-code-profile", "pool"),
    ("auth ", "auth"),
    ("osd ", "osd"),
    ("mon ", "mon"),
    ("mgr ", "mgr"),
    ("mds ", "mds"),
    ("fs ", "cluster"),
]


def classify(prefix):
    for rule_prefix, event_type in SUBSYSTEM_RULES:
        if prefix.startswith(rule_prefix):
            return event_type
    return None


def main():
    data = json.load(sys.stdin)

    result = {}
    for _key, cmd_info in data.items():
        sig = cmd_info.get("sig", [])
        perm = cmd_info.get("perm", "")
        if perm != "rw":
            continue

        prefix_parts = []
        for token in sig:
            if isinstance(token, str) and not token.startswith("{"):
                prefix_parts.append(token)
            else:
                break
        prefix = " ".join(prefix_parts)
        if not prefix:
            continue

        subsystem = classify(prefix)
        if subsystem is not None:
            result[prefix] = subsystem

    # Map event type strings to constant names
    type_const = {
        "config": "EVENT_TYPE_CONFIG",
        "crush": "EVENT_TYPE_CRUSH",
        "pool": "EVENT_TYPE_POOL",
        "auth": "EVENT_TYPE_AUTH",
        "osd": "EVENT_TYPE_OSD",
        "mon": "EVENT_TYPE_MON",
        "mgr": "EVENT_TYPE_MGR",
        "mds": "EVENT_TYPE_MDS",
        "cluster": "EVENT_TYPE_CLUSTER",
    }

    print(f'# Generated {date.today().isoformat()} — {len(result)} write commands')
    print('COMMAND_TYPE_MAP: dict[str, str] = {')
    for prefix in sorted(result.keys()):
        const = type_const.get(result[prefix], f'"{result[prefix]}"')
        print(f'    "{prefix}": {const},')
    print('}')


if __name__ == "__main__":
    main()
