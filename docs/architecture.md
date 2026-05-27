# Architecture

## System Overview

ceph-gitops follows a hub-and-spoke model where lightweight agents on mon nodes detect configuration changes and report them to a central server that maintains the git history.

```
┌─────────────┐   ┌─────────────┐   ┌─────────────┐
│  Mon Node 1 │   │  Mon Node 2 │   │  Mon Node 3 │
│  (agent)    │   │  (agent)    │   │  (agent)    │
└──────┬──────┘   └──────┬──────┘   └──────┬──────┘
       │                 │                 │
       └────────┬────────┴────────┬────────┘
                │  HTTPS + Token  │
         ┌──────▼─────────────────▼───────┐
         │    Central API Server (K8s)    │
         │  - Receives change events      │
         │  - Deduplicates events         │
         │  - Maintains git repo          │
         │  - Creates daily PRs           │
         │  - Sends webhook notifications │
         └────────────────────────────────┘
                       │
              ┌────────▼─────────┐
              │  Git Remote      │
              │  (GitHub/GitLab/ │
              │   Gitea/etc.)    │
              └──────────────────┘
```

## Agent

The agent is a Python daemon deployed on each Ceph mon node. It supports multiple pluggable watcher backends that detect Ceph events:

1. **audit_channel** (primary): Subscribes to `ceph -w --watch-channel=audit`
2. **log_file**: Tails the Ceph audit log file (`/var/log/ceph/audit.log` or similar)
3. **journal**: Reads from systemd journal
4. **mon_log_file**: Tails the mon daemon log file
5. **mon_log_journal**: Reads mon logs from systemd journal
6. **container_log**: Tails container stdout/stderr (for containerized Ceph)

An `auto` mode detects the best watcher(s) for the deployment.

Events are parsed into structured `CephEvent` objects and sent to the server via HTTPS. If the server is unreachable, events are queued locally in a file-based queue and retried when connectivity is restored.

## Server

The server is a FastAPI application that:

1. **Receives events** from agents via `POST /api/v1/events`
2. **Deduplicates** events (multiple agents may report the same change)
3. **Commits** each event to a long-lived git branch (`changes/pending`)
4. **Creates PRs** on a configurable schedule (e.g., daily at 23:00)
5. **Sends notifications** via webhooks (Slack, PagerDuty, etc.)
6. **Periodic state dumps** via SSH to a mon node for full reconciliation

## Deduplication

When multiple agents report the same cluster-wide event, the server deduplicates based on:
- Cluster FSID
- Timestamp (quantized to a configurable window, default 5s)
- Command hash (SHA-256 of the command string)

## Git Branch Model

- `main`: Approved cluster state (humans merge PRs)
- `changes/pending`: Long-lived branch with auto-committed audit events
- `state`: Historical snapshots of full cluster state (pools, CRUSH map, auth data)
- `defaults`: Defaults collection for cluster configuration

## Roadmap: Apply from Git

Currently, ceph-gitops is a **reverse GitOps / audit tool** — it captures changes *from* the cluster into git. Future versions will support forward reconciliation:

1. Read desired configuration from a git branch
2. Diff against live cluster state
3. Generate remediation commands (`ceph config set`, `ceph osd pool create`, etc.)
4. Operator manually triggers application

This completes the bidirectional GitOps loop but is not yet implemented.
