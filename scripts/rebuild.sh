#!/usr/bin/env bash
# Rebuild and restart ceph-gitops containers.
# Usage: sudo bash scripts/rebuild.sh [agent|server|both]
set -euo pipefail

TARGET="${1:-both}"
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

rebuild_agent() {
    echo "==> Building agent image..."
    podman build --no-cache -t ceph-gitops-agent -f "$SRC_DIR/agent/Dockerfile" "$SRC_DIR"
    echo "==> Restarting agent service..."
    systemctl restart ceph-gitops-agent
    echo "==> Agent status: $(systemctl is-active ceph-gitops-agent)"
}

rebuild_server() {
    echo "==> Building server image..."
    podman build --no-cache -t ceph-gitops-server -f "$SRC_DIR/server/Dockerfile" "$SRC_DIR"
    echo "==> Restarting server service..."
    systemctl restart ceph-gitops-server
    echo "==> Server status: $(systemctl is-active ceph-gitops-server)"
}

case "$TARGET" in
    agent)  rebuild_agent ;;
    server) rebuild_server ;;
    both)   rebuild_agent; rebuild_server ;;
    *)      echo "Usage: $0 [agent|server|both]"; exit 1 ;;
esac

echo "Done."
