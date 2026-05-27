# Server Setup

## Prerequisites

- Kubernetes cluster (for Helm) or Podman / Docker host
- A prepared git remote repository (GitHub, GitLab, or Gitea)
- SSH deploy key with write access for git push
- Platform API token for PR/MR creation

### Git Repository Preparation

Before deploying the server, you must create the external git repository and configure access credentials. This is a one-time setup done outside of ceph-gitops.

Use **one repository per Ceph cluster**. See the [Git Repository Setup](../README.md#git-repository-setup) section in the README for detailed per-platform instructions covering:

- Repository naming conventions (`<org>/<env>-<region>-<cluster>`)
- SSH deploy key setup for git push
- API token creation for pull request automation
- Config field mappings for GitHub, GitLab, and Gitea

## Installation Methods

### Helm (Recommended for production)

```bash
# Create secrets first
kubectl create secret generic ceph-gitops-secrets \
  --from-literal=auth-token=<agent-auth-token> \
  --from-file=git-ssh-key=~/.ssh/ceph-gitops \
  --from-literal=github-token=ghp_xxx

# Install
helm install ceph-gitops helm/ceph-gitops-server \
  --set config.git.remote_url=git@github.com:acme-infra/ceph-prod-us-east-1.git \
  --set config.clusters[0].name=prod-ceph-01 \
  --set config.clusters[0].fsid=<cluster-fsid> \
  --set secrets.existingSecret=ceph-gitops-secrets
```

### Container (Podman / Docker)

```bash
podman build -t ceph-gitops-server -f server/Dockerfile .

podman run -d \
  --name ceph-gitops-server \
  -v ./server-config.yml:/etc/ceph-gitops/server-config.yml \
  -v ceph-gitops-repo:/data/ceph-gitops-repo \
  -e CEPH_GITOPS_TOKEN=<token> \
  -e GITHUB_TOKEN=ghp_xxx \
  -p 8080:8080 \
  ceph-gitops-server
```

> Replace `podman` with `docker` if using Docker.

> **Non-root container (v0.9.13+):** The server container now runs as
> `appuser` (UID 1001) instead of root. On existing deployments, ensure
> the data volume is owned by UID 1001:
>
> ```bash
> # One-time fix for existing Podman volumes
> podman unshare chown -R 1001:1001 $(podman volume inspect ceph-gitops-repo --format '{{.Mountpoint}}')
> ```

### Direct (pip)

```bash
pip install -e server/
ceph-gitops-server -c server-config.yml
```

## Configuration

Copy `server/server-config.example.yml` and customize. Key sections:

### Git Remote

```yaml
git:
  repo_path: /data/ceph-gitops-repo
  remote_url: git@github.com:acme-infra/ceph-prod-us-east-1.git
  ssh_key_path: /data/ceph-gitops-repo/.ceph-gitops/ssh/ceph-gitops  # auto-generated if missing
```

### PR Backend

Supported backends: `github`, `gitlab`, `gitea`

```yaml
# GitHub
pr:
  backend: github
  schedule: "0 23 * * *"
  github:
    token: ${GITHUB_TOKEN}
    repo: acme-infra/ceph-prod-us-east-1   # owner/repo
    base_branch: main

# GitLab
# pr:
#   backend: gitlab
#   schedule: "0 23 * * *"
#   gitlab:
#     token: ${GITLAB_TOKEN}
#     url: https://gitlab.com               # or self-hosted URL
#     project_id: 12345                     # numeric project ID

# Gitea
# pr:
#   backend: gitea
#   schedule: "0 23 * * *"
#   gitea:
#     url: https://gitea.example.com
#     token: ${GITEA_TOKEN}
#     repo: acme-infra/ceph-prod-us-east-1  # owner/repo
```

### State Dumps

State dumps are now **agent-driven** — agents periodically capture full cluster state (pools, CRUSH map, auth data) and send it to the server. The server stores snapshots on the `state` and `defaults` git branches. Server-side SSH state dump configuration is no longer used.

### Webhooks

```yaml
notifications:
  webhooks:
    - name: slack-ops
      url: https://hooks.slack.com/services/xxx/yyy/zzz
      events: [change, daily_summary, error]
```

## API Reference

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | /api/v1/events | Bearer token | Receive agent events |
| GET | /api/v1/health | None | Health check |
| GET | /api/v1/status | None | Cluster status |
| POST | /api/v1/trigger-pr | Bearer token | Manual PR creation |
| POST | /api/v1/trigger-dump | Bearer token | Manual state dump |

## Troubleshooting

- **Git push fails**: Verify SSH key permissions and remote URL.
- **PR creation fails**: Check API token permissions (needs repo/PR write access).
- **State dump fails**: Verify SSH connectivity to mon node.
