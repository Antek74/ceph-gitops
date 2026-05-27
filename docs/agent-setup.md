# Agent Setup

## Prerequisites

- Ceph cluster with mon nodes (package/systemd or cephadm-managed)
- Podman or Docker on each mon node
- `ceph-common` installed on the host (provides `/usr/bin/ceph` and libraries)
- Network connectivity from the agent to: (1) Ceph monitors, (2) the central server

## Dedicated Keyring (Required)

Create a read-only ceph auth entity for the agent. This only needs `mon` and `mgr`
read access — the agent never modifies the cluster.

```bash
# Run on any mon node (one-time per cluster)
ceph auth get-or-create client.gitops-agent \
  mon 'allow r' \
  mgr 'allow r' \
  -o /etc/ceph/ceph.client.gitops-agent.keyring

# Make readable by non-root (safe — read-only caps only)
chmod 644 /etc/ceph/ceph.client.gitops-agent.keyring
```

The keyring is stored in the ceph monitor database and automatically available on
all mon nodes. The file just needs to exist on each node where the agent runs.

## Installation Methods

### cephadm (Recommended)

Deploy on all mon nodes automatically:

```bash
python3 cephadm/ceph-gitops-agent.py deploy \
  --server-url https://ceph-gitops-server:8080 \
  --token <auth-token> \
  --cluster-name prod-ceph-01
```

To view the generated spec without deploying:

```bash
python3 cephadm/ceph-gitops-agent.py spec \
  --server-url https://ceph-gitops-server:8080 \
  --token <auth-token>
```

### Container (Podman / Docker)

```bash
podman build -t ceph-gitops-agent -f agent/Dockerfile .

podman run -d \
  --name ceph-gitops-agent \
  -v /usr/bin/ceph:/usr/bin/ceph:ro \
  -v /etc/ceph:/etc/ceph:ro \
  -v ./agent-config.yml:/etc/ceph-gitops/agent-config.yml:ro \
  -v agent-queue:/var/lib/ceph-gitops/event-queue \
  -e CEPH_GITOPS_TOKEN=<token> \
  -p 8081:8081 \
  ceph-gitops-agent
```

The container runs as non-root (`appuser`) by default. No `--privileged`, no
`--cap-add`, no `--pid host` needed.

> Replace `podman` with `docker` if using Docker.

### Legacy nsenter mode

For deployments that cannot mount the ceph binary (e.g., minimal host without
`ceph-common`), the agent can use `nsenter` to access host tools. This requires
running as root:

```bash
podman run -d \
  --name ceph-gitops-agent \
  --user root \
  --pid host \
  --cap-add SYS_PTRACE --cap-add SYS_ADMIN \
  --security-opt apparmor=unconfined \
  -v ./agent-config.yml:/etc/ceph-gitops/agent-config.yml:ro \
  -v agent-queue:/var/lib/ceph-gitops/event-queue \
  -e CEPH_GITOPS_TOKEN=<token> \
  -p 8081:8081 \
  ceph-gitops-agent
```

With `agent-config.yml`:

```yaml
watcher:
  ceph_cmd_prefix: "nsenter -t 1 -m -- sudo "
  ceph_user: ""  # uses admin keyring via nsenter
```

> **Note**: Prefer the standard (non-nsenter) deployment. Use `--cap-add` instead
> of `--privileged` — it grants only the specific capabilities needed for `nsenter`.
> `apparmor=unconfined` is required because the default container AppArmor profile
> blocks access to `/proc/*/ns/*` even with the right capabilities.

## Configuration

Copy `agent/agent-config.example.yml` and customize:

```yaml
cluster_name: prod-ceph-01
cluster_fsid: auto

watcher:
  type: audit_channel
  ceph_user: "client.gitops-agent"   # dedicated read-only keyring
  ceph_cmd_prefix: ""                # empty for standard deployments

server:
  url: https://ceph-gitops-server:8080
  token: ${CEPH_GITOPS_TOKEN}

queue:
  path: /var/lib/ceph-gitops/event-queue

state_dump:
  enabled: true
  schedule: "0 */4 * * *"

defaults_dump:
  enabled: true

health:
  port: 8081
```

### Watcher Types

| Type | Description | Use When |
|------|-------------|----------|
| `audit_channel` | `ceph -w --watch-channel=audit` | Default, recommended |
| `container_log` | Tail cephadm mon container stdout | Ceph Squid (19.x) where audit channel lacks command details |
| `mon_log_file` | Tail mon daemon log file | When log files are on host filesystem |
| `mon_log_journal` | Follow mon systemd journal | Package/systemd Ceph deployments |
| `log_file` | Tail audit log file directly | Simple fallback |
| `journal` | Read from systemd journal | Legacy fallback |
| `auto` | Auto-detect best available | Tries all sources in priority order |

### Deployment Matrix

| Ceph deployment | Watcher | ceph_cmd_prefix | ceph_user | Root? | Container flags |
|----------------|---------|-----------------|-----------|-------|-----------------|
| Package/systemd | `audit_channel` | `""` | `client.gitops-agent` | No | `-v /usr/bin/ceph:ro -v /etc/ceph:ro` |
| cephadm | `audit_channel` | `""` | `client.gitops-agent` | No | `-v /usr/bin/ceph:ro -v /etc/ceph:ro` |
| Any (nsenter) | any | `"nsenter -t 1 -m -- sudo "` | `""` | Yes | `--user root --pid host --cap-add SYS_PTRACE --cap-add SYS_ADMIN --security-opt apparmor=unconfined` |

## Health Check

The agent exposes a health endpoint at `http://<host>:8081/health`.

## Troubleshooting

- **Agent can't connect to server**: Check `server.url` and `server.token`. Events will be queued locally.
- **Permission denied on ceph commands**: Ensure the `client.gitops-agent` keyring exists and is readable (`chmod 644`).
- **No events detected**: Ensure Ceph audit logging is enabled (`ceph config set global mon_cluster_log_to_file true`).
- **Queue growing**: Server may be unreachable. Check network and server health.
- **ceph binary not found**: Mount `/usr/bin/ceph` from the host (may also need ceph Python modules and shared libraries).
