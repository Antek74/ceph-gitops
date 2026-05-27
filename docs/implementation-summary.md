# Implementation Summary

## What Was Built (55 files)

### `agent/` - Mon Node Daemon
- **`models.py`** - Pydantic v2 models: `CephEvent`, `EventBatch`, `EventResponse`. `CephEvent.dedup_key()` generates a dedup key from `(fsid, timestamp_window, command_hash)`.
- **`constants.py`** - Event types, source types, watcher types, and `COMMAND_TYPE_MAP` that maps ceph command prefixes to event types.
- **`config.py`** - `AgentConfig` Pydantic model with `${ENV_VAR}` resolution. Validates that `log_file` watcher has a path and `journal` watcher has a unit.
- **`command_map.py`** - Ceph command classification: `COMMAND_TYPE_MAP` maps command patterns (config, pool, osd, auth, fs, etc.) to event types.
- **`_subprocess.py`** - Subprocess spawning helper with automatic restart on exit and timeout handling.
- **`watchers/base.py`** - `BaseWatcher` ABC with `start()`, `stop()`, `watch()` async generator interface.
- **`watchers/audit_channel.py`** - Spawns `ceph -w --watch-channel=audit` subprocess, yields lines, auto-restarts on exit.
- **`watchers/log_file.py`** - Tails a file path, handles log rotation (inode change detection), waits for file creation.
- **`watchers/journal.py`** - Spawns `journalctl -u <unit> -f`, filters for audit-related lines.
- **`watchers/mon_log.py`** - Contains `MonLogFileWatcher` (tails `/var/log/ceph/`) and `MonLogJournalWatcher` (reads mon daemon logs from journal).
- **`watchers/container_log.py`** - Reads container stdout/stderr logs for containerized Ceph deployments.
- **`watchers/__init__.py`** - `create_watcher()` factory, `WATCHER_MAP` registry.
- **`parser.py`** - Regex-based parser for ceph audit log lines. Extracts timestamp, entity, command JSON. Reconstructs full ceph command string. `_classify_command()` maps prefix to event type via `COMMAND_TYPE_MAP`. `_extract_scope()` pulls `who`/`pool` from command JSON. `_build_description()` generates human-readable descriptions.
- **`sender.py`** - `EventSender` with `httpx.AsyncClient`. Exponential backoff retry (capped at 2^4 multiplier). File-based local queue (`events_<timestamp_ms>.json`) with configurable size limit. `flush_queue()` replays queued events on reconnect.
- **`state_dumper.py`** - `StateDumper` captures periodic snapshots of cluster state (pools, CRUSH, auth, defaults) via `ceph` CLI and sends to server.
- **`health.py`** - Starlette app on configurable port, serves `/health` with status, version, uptime.
- **`main.py`** - `Agent` class ties watcher → parser → sender. Auto-detects FSID via `ceph fsid`. Signal handlers for SIGINT/SIGTERM. CLI with `argparse`.

### `server/` - Central FastAPI Service
- **`config.py`** - `ServerConfig` with nested models for all sections (server, clusters, git, pr, dedup, state_dump, notifications). Same `${ENV_VAR}` resolution.
- **`models.py`** - Pydantic v2 models: `CephEvent`, `EventBatch`, `EventResponse`, `HealthStatus`, `ClusterStatus`, `PRInfo`, `TriggerPRRequest`, `TriggerDumpRequest`, webhook payloads.
- **`constants.py`** - Event types, API paths, commit message template, `COMMAND_TYPE_MAP` (server-side defense-in-depth copy), config section file mapping.
- **`_validation.py`** - Input validation helpers for API requests.
- **`api/events.py`** - `POST /api/v1/events`: bearer token auth via `Depends`, iterates batch, dedup check, ensure pending branch, commit event, record stats, fire webhook. `POST /api/v1/trigger-pr` and `POST /api/v1/trigger-dump` for manual triggers. `POST /api/v1/state-dumps` and `POST /api/v1/defaults-dumps` for agent-driven state capture.
- **`api/health.py`** - `GET /api/v1/health` and `GET /api/v1/status` endpoints.
- **`dedup.py`** - `EventDeduplicator` with thread-safe `dict[dedup_key, first_seen_time]`. Periodic cleanup of entries older than 10x window. `is_duplicate()` returns True for known keys.
- **`rate_limit.py`** - Rate limiting on API endpoints to prevent abuse.
- **`git_manager.py`** - `GitManager` using GitPython. `init_repo()` creates directory structure (overrides/, cluster_state/, .ceph-gitops/). `ensure_pending_branch()` creates/reuses `changes/pending` from main. `commit_event()` creates conventional commit. `push()` with SSH key env. Branch management for main, changes/pending, state, defaults.
- **`pr_backends/base.py`** - `BasePRBackend` ABC with `create_pr()` and `close()`.
- **`pr_backends/github.py`** - GitHub REST API via httpx. `POST /repos/{owner}/{repo}/pulls`.
- **`pr_backends/gitlab.py`** - GitLab REST API. `POST /api/v4/projects/{id}/merge_requests`.
- **`pr_backends/gitea.py`** - Gitea REST API. `POST /api/v1/repos/{owner}/{repo}/pulls`.
- **`pr_backends/__init__.py`** - `create_pr_backend()` factory, `PR_BACKEND_MAP` registry.
- **`pr_manager.py`** - `PRManager` lazily creates backend from config, `create_pr()` pushes branch then calls backend, `_build_pr_body()` generates markdown summary with changes summary.
- **`state_dumper.py`** - Server-side snapshot storage; receives agent-provided state dumps and commits to `state` and `defaults` branches. Auth entries are sanitized (keys stripped, only entity + caps kept).
- **`defaults_dumper.py`** - Collects config defaults from agents and maintains a unified defaults state on the `defaults` branch.
- **`scheduler.py`** - `TaskScheduler` using APScheduler `AsyncIOScheduler` with `CronTrigger`. Jobs: `_create_pr` (sends summary webhook, resets stats). `record_event()` accumulates stats. Manual trigger methods.
- **`notifier.py`** - `Notifier` sends JSON to configured webhook URLs. Filters by event type subscription. Fire-and-forget with error logging.
- **`main.py`** - `AppState` dataclass holds all components. `create_app()` wires everything together. FastAPI startup/shutdown events. CLI entry point.

### `helm/ceph-gitops-server/` - Helm Chart
- `Chart.yaml`, `values.yaml`, `templates/_helpers.tpl`
- `templates/deployment.yaml` - Mounts configmap, PVC, secrets. Liveness/readiness probes on `/api/v1/health`. Env vars from secret for tokens.
- `templates/service.yaml`, `templates/ingress.yaml`, `templates/secret.yaml`, `templates/configmap.yaml`

### `cephadm/ceph-gitops-agent.py` - Deploy Script
- Subcommands: `spec` (print YAML), `deploy` (apply via `ceph orch apply`), `remove`.
- Generates cephadm custom container spec with bind mounts for `/etc/ceph`, `/usr/bin/ceph`, persistent queue dir.

### Unit Tests (run in containers via pytest)
- **`agent/tests/test_parser.py`** - Tests for parsing ceph audit log lines, command classification, scope extraction, and description generation.
- **`agent/tests/test_config.py`** - Tests for minimal/full config, env var resolution, and validation errors.
- **`agent/tests/test_sender.py`** - Tests for local queue write and queue size limit enforcement.
- **`agent/tests/test_container_log.py`** - Tests for container log tailing.
- **`agent/tests/test_subprocess_helper.py`** - Tests for subprocess spawning and restart logic.
- **`server/tests/test_dedup.py`** - Tests for event deduplication across agents and time windows.
- **`server/tests/test_git_manager.py`** - Tests for repo init, branch management, event commits, and branch comparisons.
- **`server/tests/test_api.py`** - Tests for API endpoints (health, status, events, auth, state dumps).
- **`server/tests/test_config.py`** - Tests for minimal/full config and env var resolution.
- **`server/tests/test_pr_manager.py`** - Tests for PR generation and branch comparison logic.
- **`server/tests/test_security.py`** - Security-focused tests for auth, input validation, and access controls.

### Integration Test (runs against live cluster)
- **`scripts/integration-test.sh`** - Four-phase end-to-end test (`run`, `verify`, `merge`, `rollback`). Covers config (incl. client.rgw), pool, osd, crush, mgr, cluster (fs) event types plus auth-filtering negative test. Merge phase validates full PR lifecycle including squash-merge detection.

### Installation & Helper Scripts
- **`agent/systemd-install.py`** - Direct systemd installation helper for the agent (alternative to cephadm).
- **`server/systemd-install.py`** - Direct systemd installation helper for the server.
- **`scripts/rebuild.sh`** - Build container images and restart systemd services.
- **`scripts/bump-version.sh`** - Bump version across VERSION and all build artifacts (pyproject.toml, Helm chart).
- **`scripts/gen_command_map.py`** - Regenerate `COMMAND_TYPE_MAP` from Ceph CLI metadata.

### CI
- **`.github/workflows/ci.yml`** - GitHub Actions CI pipeline: Ruff lint, agent + server tests, Helm lint, API smoke test.
- **`.github/workflows/ci-smoke-test.sh`** - Smoke test script for the API (start server, post test event, verify git commit).

## Tech Stack
- Python 3.11+, FastAPI, uvicorn, Pydantic v2, GitPython, httpx, APScheduler, PyYAML, Starlette (agent health)

## Key Design Decisions
- **Dedup key** = `sha256(command)[:16]` + timestamp quantized to window boundary + cluster FSID
- **State files** append change log entries; full reconciliation happens via periodic state dumps
- **Conventional commits** format: `<type>(<scope>): <description>` with metadata in body
- **Auth sanitization**: `auth.yml` stores only entity names and caps, never keys
- **Queue**: simple JSON files named `events_<epoch_ms>.json`, sorted for FIFO replay
