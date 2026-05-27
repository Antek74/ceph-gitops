# ceph-gitops

GitOps framework for tracking Ceph cluster configuration changes in a git repository.

## Overview

ceph-gitops automatically tracks all auditable Ceph admin operations (config changes, CRUSH map modifications, pool operations, auth changes, etc.) in a git repository, providing:

- Full attribution (who changed what, when)
- Daily pull requests for review
- Webhook notifications for real-time alerts
- Periodic full state dumps as a safety net
- Foundation for future "apply from git" reconciliation

### Scope: Audit & Change Tracking (v0.9.14)

**Current**: ceph-gitops is a **reverse GitOps / audit tool**. It captures what happens *in* your cluster and commits it to git. Think of it as a compliance and drift-detection tool for Ceph.

**Future**: Applying changes from git back to the cluster (forward GitOps / reconciliation) is planned but not yet implemented. See [Feature Plan](#feature-plan) below.

## Architecture

```
Mon Nodes (agents)  ──HTTPS──▶  Central Server (K8s)  ──git push──▶  Git Remote
                                  │
                                  ├── Deduplicates events
                                  ├── Commits to changes/pending branch
                                  ├── Creates PRs on schedule
                                  └── Sends webhook notifications
```

### Components

- **Agent**: Lightweight daemon on each mon node. Watches the Ceph audit channel and POSTs events to the server. Both
  ceph deployment models (package/containerized) are supported.
- **Server**: FastAPI service that receives events, manages the git repository, creates PRs, and sends notifications.

## Quick Start

### Server (Container)

```bash
# Configure
cp server/server-config.example.yml server-config.yml
# Edit server-config.yml with your settings

# Run
podman build -t ceph-gitops-server -f server/Dockerfile .
podman run -v ./server-config.yml:/etc/ceph-gitops/server-config.yml \
           -v ./repo:/data/ceph-gitops-repo \
           -p 8080:8080 \
           ceph-gitops-server
```

> Replace `podman` with `docker` if using Docker.

### Server (Helm)

```bash
helm install ceph-gitops helm/ceph-gitops-server \
  --set config.git.remote_url=git@github.com:org/ceph-config.git \
  --set secrets.authToken=mytoken \
  --set secrets.githubToken=ghp_xxx
```

### Agent (cephadm)

```bash
python3 cephadm/ceph-gitops-agent.py deploy \
  --server-url https://ceph-gitops-server:8080 \
  --token mytoken \
  --cluster-name prod-ceph-01
```

### Agent (Container)

```bash
podman build -t ceph-gitops-agent -f agent/Dockerfile .
podman run -v /usr/bin/ceph:/usr/bin/ceph:ro \
           -v /etc/ceph:/etc/ceph:ro \
           -v ./agent-config.yml:/etc/ceph-gitops/agent-config.yml:ro \
           -e CEPH_GITOPS_TOKEN=mytoken \
           ceph-gitops-agent
```

> Replace `podman` with `docker` if using Docker.

## Git Repository Setup

The server pushes committed state to an external git repository and creates pull requests against it. **You must prepare this repository yourself** before deploying the server — ceph-gitops does not create it for you.

### Naming Convention

Use **one repository per Ceph cluster**. The recommended naming convention encodes your organizational hierarchy:

```
<org>/<environment>/<region>/<cluster-name>
```

How this maps to each platform:

| Platform | Supports nested paths? | Example |
|----------|----------------------|---------|
| GitHub | No — encode hierarchy in repo name | `acme-infra/ceph-prod-us-east-1` |
| GitLab | Yes — use nested groups | `acme-infra/production/us-east-1/ceph-cluster-01` |
| Gitea | No — encode hierarchy in repo name | `acme-infra/ceph-prod-us-east-1` |

### Two Auth Mechanisms

The server uses two separate credentials to interact with the remote:

1. **Git push (SSH)** — An SSH deploy key for `git push`. Auto-generated on first start if not found at `git.ssh_key_path`. The public key is logged on startup so you can add it to your remote's deploy keys.
2. **PR creation (API token)** — A platform-specific API token for creating pull requests. Configured under `pr.<backend>`.

### GitHub

```bash
# 1. Create the repository (via GitHub UI or API)

# 2. Start the server — it auto-generates an SSH deploy key and logs the public key.
#    Copy the public key from the server logs and add it as a deploy key with write access:
#    Repository → Settings → Deploy Keys → Add deploy key (check "Allow write access")

# 3. Create a fine-grained Personal Access Token scoped to this repository
#    Scopes needed: pull_requests:write, contents:write
#    https://github.com/settings/tokens?type=beta
#
#    NOTE: Fine-grained tokens are bound to specific repository IDs.
#    If you delete and recreate the repository, you must create a new token.
```

Server config:

```yaml
git:
  remote_url: git@github.com:acme-infra/ceph-prod-us-east-1.git
  ssh_key_path: /data/ceph-gitops-repo/.ceph-gitops/ssh/ceph-gitops  # auto-generated if missing
pr:
  backend: github
  github:
    token: ${GITHUB_TOKEN}
    repo: acme-infra/ceph-prod-us-east-1   # owner/repo
    base_branch: main
```

### GitLab

```bash
# 1. Create a project under a nested group (via UI or API)
#    Example path: acme-infra/production/us-east-1/ceph-cluster-01

# 2. Add a deploy key with write access
#    Settings → Repository → Deploy Keys → Add key (check "Grant write permissions")

# 3. Create a project access token (or personal access token)
#    Settings → Access Tokens → Add token (scope: api)
#    Note the numeric project ID from Settings → General
```

Server config:

```yaml
git:
  remote_url: git@gitlab.com:acme-infra/production/us-east-1/ceph-cluster-01.git
  ssh_key_path: /data/ceph-gitops-repo/.ceph-gitops/ssh/ceph-gitops  # auto-generated if missing
pr:
  backend: gitlab
  gitlab:
    token: ${GITLAB_TOKEN}
    url: https://gitlab.com            # or your self-hosted instance
    project_id: 12345                  # numeric project ID
```

### Gitea

```bash
# 1. Create a repository (via UI or API)
#    Under organization: acme-infra, repo name: ceph-prod-us-east-1

# 2. Add a deploy key with write access
#    Settings → Deploy Keys → Add key (check "Enable Write Access")

# 3. Create an access token
#    Settings → Applications → Generate Token (scope: repo)
```

Server config:

```yaml
git:
  remote_url: git@gitea.example.com:acme-infra/ceph-prod-us-east-1.git
  ssh_key_path: /data/ceph-gitops-repo/.ceph-gitops/ssh/ceph-gitops  # auto-generated if missing
pr:
  backend: gitea
  gitea:
    url: https://gitea.example.com
    token: ${GITEA_TOKEN}
    repo: acme-infra/ceph-prod-us-east-1   # owner/repo
```

## Configuration

See [agent-config.example.yml](agent/agent-config.example.yml) and [server-config.example.yml](server/server-config.example.yml) for full configuration reference.

## Git Repository Structure

The tracked config repo uses this structure:

```
config/
  global.yml, mon.yml, osd.yml, mgr.yml, mds.yml, client.yml
  overrides/
    osd.0.yml, osd.1.yml, ...
pools.yml
crush_map.yml
auth.yml          # Capabilities only, no secrets
cluster_info.yml
```

## Branch Model

The server maintains four branches in the git repository:

| Branch | Purpose | Updated by |
|--------|---------|------------|
| `main` | Approved configuration baseline (read-only) | Merged PRs only |
| `changes/pending` | Accumulates audit-event commits; one long-lived PR until merged | Server (on each event) |
| `state` | Current cluster config from `ceph config dump` | Periodic state dumps |
| `defaults` | Ceph built-in default values for every overridden key | Agent startup |

### How branches interact during PR creation

When the server creates or updates a PR, it combines data from all branches:

1. **Sync state → pending** — copies `config/*.yml` and `pools.yml` from `state` to `changes/pending` so the PR diff shows actual config file changes.
2. **Generate `last_agent_audit.log`** — deduplicates commands from event commits on `changes/pending`, filters out no-ops by comparing against `main` (already approved) and `defaults` (value matches Ceph default). Includes drift annotations for config differences not captured by the agent.
3. **Generate `overrides.yml`** — compares `state` vs `defaults` and lists only values that differ from Ceph built-in defaults. This is the authoritative view of all cluster customizations.
4. **Push and create/update PR** — pushes `changes/pending` to the remote and creates or updates the PR against `main`.

### PR contents

Each PR contains:

- **Config file diffs** (`config/*.yml`, `pools.yml`) — actual changes since last approval
- **`last_agent_audit.log`** — commands captured by the agent since last merge. May be incomplete if the agent was offline. Shows net effect (last value per key wins). Not a script — a log for review context.
- **`overrides.yml`** — all config values that differ from Ceph defaults, grouped by section. The complete picture regardless of agent uptime.

### Comparing branches

- `main` vs `changes/pending` — what changed since last approval
- `defaults` vs `main` — how far your overrides deviate from Ceph defaults
- `git diff defaults..main -- config/` — side-by-side default vs override values

## Config Defaults Collection

The `defaults` branch captures Ceph's built-in default values for every config key that has been overridden. This makes it easy to see how overrides compare to defaults and to detect when a Ceph upgrade changes default values.

### Agent Side

The defaults dump runs **once on agent startup** (not periodically — defaults only change on Ceph package upgrades).

1. **Discover overridden keys** — runs `ceph config dump --format=json` to get all config entries that have been explicitly set. Each entry has a `name` and `section` (e.g., `global`, `mon`, `osd`).

2. **Deduplicate keys** — builds a map of `key_name -> [sections]`. If `mon_allow_pool_delete` is overridden in both `global` and `mon`, it appears once with `overridden_sections: ["global", "mon"]`.

3. **Fetch metadata** — for each unique key, runs `ceph config help <key> --format=json` to get the built-in default value, type (`bool`/`int`/`str`/etc.), level (`basic`/`advanced`/`dev`), description, and min/max bounds. Throttled to 5 concurrent calls via `asyncio.Semaphore`.

4. **Get Ceph version** — runs `ceph version --format=json` once.

5. **Send to server** — POSTs the collected data to `POST /api/v1/defaults-dumps` as a single request. No retries — the next agent restart will naturally retry.

### Server Side

1. **Auth** — validates the cluster FSID and bearer token (same as state dumps).
2. **Branch switch** — checks out (or creates) the `defaults` branch, forked from `main`.
3. **Write files** — groups entries by section and writes per-section YAML files using the same path layout as config overrides (`config/global.yml`, `config/mon.yml`, `config/overrides/client.rgw.yml`, etc.). Entries are sorted by name for stable diffs.
4. **Commit** — diffs against HEAD and only commits if something changed. Commit message: `config(defaults): Ceph default values (v19.2.0)`.
5. **Push** — pushes the `defaults` branch to the remote.
6. **Switch back** — returns to the `changes/pending` branch so subsequent event commits land correctly.

### What Appears on GitHub

A `defaults` branch with per-section YAML files using the same format as config overrides:

```yaml
# config/global.yml on the defaults branch
section: global
config:
- name: debug_ms
  value: 0/5
  level: advanced
  mask: ''
- name: log_to_file
  value: 'true'
  level: basic
  mask: ''
```

When Ceph is upgraded and the agent restarts, any changed defaults produce a new commit on the `defaults` branch, making the changes visible in the commit diff.

## Commit Format

Uses Conventional Commits:

```
config(osd): set osd_max_backfills to 2

Entity: client.admin
Cluster: prod-ceph-01
Command: ceph config set osd osd_max_backfills 2
Timestamp: 2026-02-10T14:32:15Z
Source: audit_channel
```

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| POST | /api/v1/events | Receive events from agents |
| POST | /api/v1/state-dumps | Receive periodic state dumps from agents |
| POST | /api/v1/defaults-dumps | Receive Ceph default values from agents |
| GET | /api/v1/health | Health check |
| GET | /api/v1/status | Cluster status |
| POST | /api/v1/trigger-pr | Manually trigger PR creation |
| POST | /api/v1/trigger-dump | Manually trigger state dump |

## Upgrading

### v0.9.13: Non-root container

Starting with v0.9.13, the server container runs as `appuser` (UID 1001)
instead of root. **New installations require no extra steps** — the container
creates directories with the correct ownership.

**Existing deployments** must fix ownership of the data volume before upgrading:

```bash
# Podman (root mode)
sudo chown -R 1001:1001 $(sudo podman volume inspect ceph-gitops-repo --format '{{.Mountpoint}}')

# Docker
sudo chown -R 1001:1001 $(docker volume inspect ceph-gitops-repo --format '{{.Mountpoint}}')
```

Then rebuild and restart the server as usual.

### v0.9.14: Agent security hardening

**Non-root container (H1)** — The agent container now runs as `appuser` (UID 1001),
matching the server. No `--privileged` flag needed. Ceph access uses a dedicated
read-only keyring mounted from the host.

**Shell injection prevention (M6)** — All subprocess calls now use `shell=False`
with explicit argument lists. External data (mon names, config keys) is validated
against `[A-Za-z0-9._-]` before use.

#### Standard deployment (non-root, no special capabilities)

This is the default and recommended mode. The agent connects to the Ceph monitor
over the network using a dedicated read-only keyring — no host namespace access
required.

```bash
# One-time setup: create a read-only keyring on any mon node
ceph auth get-or-create client.gitops-agent \
  mon 'allow r' mgr 'allow r' \
  -o /etc/ceph/ceph.client.gitops-agent.keyring
chmod 644 /etc/ceph/ceph.client.gitops-agent.keyring

# Run the agent — no root, no capabilities, no --privileged
podman run -d \
  -v /usr/bin/ceph:/usr/bin/ceph:ro \
  -v /etc/ceph:/etc/ceph:ro \
  -v ./agent-config.yml:/etc/ceph-gitops/agent-config.yml:ro \
  -e CEPH_GITOPS_TOKEN=<token> \
  ceph-gitops-agent
```

#### Legacy nsenter deployment (requires root + two capabilities)

Some environments cannot mount the host ceph binary (e.g., minimal hosts without
`ceph-common`). In this mode, the agent uses `nsenter` to execute ceph commands
inside the host's mount namespace. This requires `--user root` and two specific
Linux capabilities:

```bash
podman run -d \
  --user root \
  --pid host \
  --cap-add SYS_PTRACE --cap-add SYS_ADMIN \
  --security-opt apparmor=unconfined \
  -v ./agent-config.yml:/etc/ceph-gitops/agent-config.yml:ro \
  -e CEPH_GITOPS_TOKEN=<token> \
  ceph-gitops-agent
```

**Why root, these capabilities, and AppArmor unconfined?**

`nsenter -t 1 -m --` enters PID 1's mount namespace to access host binaries. The
Linux kernel requires:

| Flag | Why nsenter needs it | What it does NOT grant |
|------|---------------------|----------------------|
| `CAP_SYS_PTRACE` | Required to reference another process's namespace (`/proc/1/ns/mnt`) | Does not allow attaching debuggers or reading process memory — `ptrace()` also requires same-UID or `PTRACE_ATTACH` permission, which a non-root-in-namespace process lacks |
| `CAP_SYS_ADMIN` | Required by `setns()` syscall to enter a mount namespace | Does not grant the full set of `--privileged` powers — it allows mount namespace operations but not raw disk access, kernel module loading, or network reconfiguration |
| `apparmor=unconfined` | The default container AppArmor profile blocks access to `/proc/*/ns/*` even with the right capabilities. Without this, `nsenter` gets `Operation not permitted` | Only disables AppArmor confinement — capabilities are still restricted to the two listed above. Does not grant device access, kernel module loading, or any additional syscall permissions |

**Why `--cap-add` instead of `--privileged`?**

`--privileged` grants **all** ~40 Linux capabilities plus full device access, and
also disables seccomp and AppArmor. An attacker who compromises a `--privileged`
container effectively owns the host. Our approach grants exactly 2 capabilities
and disables only AppArmor — the minimum needed for `nsenter`. An attacker inside
this container:

- **Cannot** load kernel modules (`CAP_SYS_MODULE`)
- **Cannot** access raw block devices (`CAP_SYS_RAWIO`, no device passthrough)
- **Cannot** change network configuration (`CAP_NET_ADMIN`)
- **Cannot** override file permissions (`CAP_DAC_OVERRIDE` — not granted)
- **Can** see host mount namespace (required for nsenter to work), but the
  agent's own filesystem is still the container image — host files are not
  writable unless explicitly mounted with `:rw`

> **Custom seccomp profiles**: The default Podman/Docker seccomp profile allows
> `setns()` when `CAP_SYS_ADMIN` is present, so nsenter works without seccomp
> changes. If your environment uses a custom seccomp profile, ensure `setns` is
> in the allowlist.

**Recommendation**: Use the standard (non-root) deployment whenever possible.
Reserve nsenter mode for environments that genuinely cannot provide the ceph
binary via volume mount.

See [docs/security.md](docs/security.md) for the full security model and threat
analysis.

## Development

**Unit tests** run inside containers (never `pip install` on the host):

```bash
# Build and run tests for each package
sudo podman build -t ceph-gitops-agent -f agent/Dockerfile .
sudo podman run --rm ceph-gitops-agent python -m pytest tests/ -v

sudo podman build -t ceph-gitops-server -f server/Dockerfile .
sudo podman run --rm ceph-gitops-server python -m pytest tests/ -v
```

**With coverage report** (HTML breakdown of tested code):

```bash
# Install pytest-cov in the container
sudo podman run --rm -v $(pwd)/htmlcov:/app/htmlcov \
  ceph-gitops-agent \
  bash -c "pip install pytest-cov && \
    pytest agent/tests/ server/tests/ \
      --cov=ceph_gitops_agent \
      --cov=ceph_gitops_server \
      --cov-report=html \
      --cov-report=term-missing"

# View the report
open htmlcov/index.html
```

Current test coverage: **93%** (196 test functions across 13 files)

**Integration tests** run against a live Ceph cluster with running agent + server:

```bash
sudo bash scripts/integration-test.sh run       # Fire ceph write commands
sudo bash scripts/integration-test.sh verify    # Check commits appeared
sudo bash scripts/integration-test.sh merge     # PR lifecycle: create → merge → verify cleanup
sudo bash scripts/integration-test.sh rollback  # Undo all cluster changes
```

**Helper scripts:**

| Script | Purpose |
|--------|---------|
| `scripts/rebuild.sh` | Build container images and restart systemd services |
| `scripts/gen_command_map.py` | Regenerate COMMAND_TYPE_MAP from Ceph CLI metadata |

## Feature Plan

### Current: Reverse GitOps (cluster → git)

The current implementation captures cluster state into git:
- Agent detects config changes via audit channel → server commits to git
- Periodic state dumps ensure completeness
- PRs provide human review of accumulated changes
- `main` branch represents the last approved state

### Planned: Forward GitOps (git → cluster)

Approved PR merges will trigger agents to apply configuration changes back to the cluster — completing the bidirectional GitOps loop. This feature is not yet implemented.

## License

This project is licensed under the **MIT License**. See [LICENSE](LICENSE) for details.

### Third-Party Dependencies

All dependencies use permissive licenses (MIT or BSD-3-Clause) fully compatible with MIT.

| Package | Used By | License |
|---------|---------|---------|
| pydantic | agent, server | MIT |
| httpx | agent, server | BSD-3-Clause |
| pyyaml | agent, server | MIT |
| uvicorn | agent, server | BSD-3-Clause |
| starlette | agent | BSD-3-Clause |
| croniter | agent | MIT |
| fastapi | server | MIT |
| gitpython | server | BSD-3-Clause |
| apscheduler | server | MIT |

## Documentation

- [Architecture](docs/architecture.md)
- [Agent Setup](docs/agent-setup.md)
- [Server Setup](docs/server-setup.md)
- [Security Model](docs/security.md)
