# Security Model

ceph-gitops is a **read-only monitoring** system. It watches Ceph cluster
configuration changes and records them in a git repository. Neither the agent
nor the server ever modifies the Ceph cluster.

## Architecture Overview

```
┌─────────────────────────┐         HTTPS + Bearer token         ┌──────────────────────┐
│  Agent (mon node)       │ ──────────────────────────────────▶   │  Server (central)    │
│  Non-root container     │                                      │  Non-root container  │
│  Read-only ceph access  │                                      │  Git repo + PR API   │
└────────┬────────────────┘                                      └──────────────────────┘
         │
         │ msgr2 (ceph native protocol)
         │ Authenticated via keyring
         ▼
┌─────────────────────────┐
│  Ceph Monitor            │
│  (read-only access)      │
└─────────────────────────┘
```

## Agent Security

### Non-root container (H1, v0.9.14)

The agent container runs as `appuser` (UID 1001) by default. It does **not**
require `--privileged`, `--cap-add`, or `--pid host`.

Ceph CLI access is provided by mounting the host's ceph binary and config:

```bash
podman run -d \
  -v /usr/bin/ceph:/usr/bin/ceph:ro \
  -v /etc/ceph:/etc/ceph:ro \
  ceph-gitops-agent
# Runs as appuser — no root, no privileges
```

### Dedicated read-only keyring

The agent authenticates to the Ceph monitor using a dedicated auth entity with
**read-only** capabilities:

```bash
ceph auth get-or-create client.gitops-agent \
  mon 'allow r' \
  mgr 'allow r' \
  -o /etc/ceph/ceph.client.gitops-agent.keyring
chmod 644 /etc/ceph/ceph.client.gitops-agent.keyring
```

| Capability | What it allows | What it blocks |
|-----------|----------------|----------------|
| `mon 'allow r'` | Read config, status, pool list, crush map, OSD/mon/fs/mgr dumps, audit channel | Auth listing (`ceph auth ls`), config changes, pool creation, auth modifications, any write operation |
| `mgr 'allow r'` | Read manager status and module info | Module configuration, dashboard access |

> **Note**: `ceph auth ls` requires elevated caps beyond `mon 'allow r'`. When
> using the dedicated read-only keyring, the agent automatically skips `auth_ls`
> in state dumps. The `auth.yml` state file is only populated when the agent uses
> the admin keyring (`ceph_user: ""`). This is by design — exposing auth entities
> in git is optional and requires a deliberate choice to use broader caps.

**Even if the agent container is compromised**, the attacker can only read
cluster metadata — they cannot modify configuration, create pools, change auth
keys, or affect cluster state in any way.

### No shell injection (M6, v0.9.14)

All subprocess calls use `shell=False` with explicit argument lists:

```python
# Safe: arguments passed directly to execve(), no shell interpretation
argv = build_argv(prefix, "ceph", "config", "dump", "--format=json",
                  ceph_user="client.gitops-agent")
subprocess.run(argv)  # shell=False (default)

# Async watchers use create_subprocess_exec (not _shell)
proc = await asyncio.create_subprocess_exec(*argv, ...)
```

Key protections:

- **`shlex.split()`** safely tokenizes the `ceph_cmd_prefix` config string
- **`validate_name()`** rejects shell metacharacters in external data (mon names,
  config keys) before interpolation — only `[A-Za-z0-9._-]` accepted
- **Three glob-expansion calls** (log file detection, journald detection) use
  explicit `["bash", "-c", "..."]` with hardcoded strings, not Python f-string
  interpolation
- **No `shell=True` anywhere** in the agent codebase

### No ceph-common in image

The agent Docker image does not include ceph packages. The host provides the
ceph binary and libraries via read-only volume mounts. This:

- Avoids version compatibility issues between image and cluster
- Keeps the image minimal (smaller attack surface)
- Ensures the agent uses the same ceph version as the cluster

## Server Security

### Non-root container (M8, v0.9.13)

The server runs as `appuser` (UID 1001). The git repository directory is
owned by this user.

### Authentication and authorization

- **Bearer token auth** — every API request requires a valid token in the
  `Authorization: Bearer <token>` header
- **Constant-time comparison** — tokens are compared using `hmac.compare_digest()`
  to prevent timing side-channel attacks
- **Per-token FSID authorization** — each token is associated with specific
  cluster FSIDs. A token for cluster A cannot submit events for cluster B
- **Startup warning** — if no tokens are configured, the server logs a warning
  at startup (no silent open-access mode)

### Rate limiting and input validation

- **Per-token rate limiting** — prevents a single agent from overwhelming the
  server with requests
- **Request body size limit** — 64 MiB maximum, enforced before JSON parsing.
  Handles both `Content-Length` and chunked/streaming bodies
- **FSID validation** — events for unknown cluster FSIDs are rejected (HTTP 403)
- **Command allowlist** — only write-operation ceph commands (from
  `COMMAND_TYPE_MAP`) are accepted. Read-only commands like `ceph status`,
  `ceph mon metadata` are silently skipped

### Information disclosure prevention

- **No API docs exposed** — Swagger/ReDoc/OpenAPI endpoints are disabled
- **Generic error messages** — internal errors return "Internal error processing
  event" to clients, never stack traces or internal state
- **Structured logging** — sensitive values (commands, descriptions) are
  redacted in log output via `redact_for_log()`

### Concurrency safety

- **Async git lock** — all git operations (commits, branch switches, pushes)
  are serialized via `asyncio.Lock()` to prevent race conditions from
  concurrent API requests and the scheduled PR job

### Transport security

- **HTTPS warning** — the agent logs a warning at startup if the server URL
  does not use HTTPS, since bearer tokens would be sent in cleartext

## Network Model

| Connection | Protocol | Authentication | Direction |
|-----------|----------|----------------|-----------|
| Agent → Server | HTTPS | Bearer token | Outbound from mon node |
| Agent → Ceph monitor | msgr2 (TCP 3300/6789) | Ceph keyring | Local or LAN |
| Server → Git remote | SSH | Deploy key | Outbound to GitHub/GitLab/Gitea |
| Server → Webhook | HTTPS | Configured per endpoint | Outbound |

No inbound ports are required on the agent (the health check endpoint on
port 8081 is optional and can be disabled).

## Deployment Checklist

| Item | Responsibility | Command/Action |
|------|---------------|----------------|
| Create agent keyring | Ceph admin | `ceph auth get-or-create client.gitops-agent mon 'allow r' mgr 'allow r'` |
| Set keyring permissions | Ceph admin | `chmod 644 /etc/ceph/ceph.client.gitops-agent.keyring` |
| Generate auth token | Server admin | Configure in `server-config.yml` per cluster FSID |
| Enable HTTPS | Network admin | TLS termination or direct HTTPS on server |
| Mount ceph binary | Container deployer | `-v /usr/bin/ceph:/usr/bin/ceph:ro -v /etc/ceph:/etc/ceph:ro` |

## Threat Model

### In scope (mitigated)

- Shell injection via config values or external data → `shell=False` everywhere
- Privilege escalation from compromised agent → non-root container, read-only keyring
- Token theft via network sniffing → HTTPS enforcement (warning if not used)
- Timing attacks on token validation → `hmac.compare_digest()`
- Request flooding → per-token rate limiting, body size limits
- Information leakage via error messages → generic client errors, redacted logs
- Git race conditions → async lock serialization

### Out of scope (trusted)

- **Ceph cluster integrity** — if a Ceph monitor is compromised, it can feed
  false data to the agent. ceph-gitops does not verify cluster state against
  an independent source.
- **Host OS security** — if the host is compromised, the mounted ceph binary
  could be replaced with a malicious version. Standard OS hardening applies.
- **Git remote integrity** — the server trusts the git remote (GitHub/GitLab/Gitea)
  for push operations. Compromise of the git hosting platform is out of scope.
- **Keyring distribution** — ceph-gitops trusts ceph's built-in keyring
  distribution mechanism. It does not independently verify keyring authenticity.

## Version History

| Version | Changes |
|---------|---------|
| 0.9.13 | Server: non-root container (M8), bearer token auth with constant-time comparison (M2), per-token FSID authorization (M3), rate limiting (M4), body size limit (F1), generic errors (F3), disabled API docs (F6), git lock (F5), HTTPS warning (F7), no-auth startup warning (F4) |
| 0.9.14 | Agent: non-root container (H1), dedicated read-only keyring, shell=False refactor (M6), input validation for external data |
