#!/usr/bin/env bash
# CI Smoke Test: start server, send an event, verify git commit
set -euo pipefail

CONTAINER_NAME="ci-smoke-server"
VOLUME_NAME="ci-smoke-repo"
CONFIG_PATH="$(pwd)/ci/server-config.ci.yml"
SERVER_PORT=8080
MAX_WAIT=30

cleanup() {
    echo "--- Cleaning up ---"
    docker rm -f "$CONTAINER_NAME" 2>/dev/null || true
    docker volume rm "$VOLUME_NAME" 2>/dev/null || true
}
trap cleanup EXIT

echo "=== 1. Setting up git repo volume ==="
docker volume create "$VOLUME_NAME"
docker run --rm \
    -v "${VOLUME_NAME}:/data/ceph-gitops-repo" \
    --entrypoint bash \
    ceph-gitops-server-test \
    -c '
        cd /data/ceph-gitops-repo &&
        git init &&
        git config user.name "ci-init" &&
        git config user.email "ci@test" &&
        mkdir -p config &&
        echo "---" > config/.gitkeep &&
        git add -A &&
        git commit -m "init: empty repo for CI smoke test"
    '

echo "=== 2. Starting server container ==="
docker run -d \
    --name "$CONTAINER_NAME" \
    -p "${SERVER_PORT}:8080" \
    -v "${VOLUME_NAME}:/data/ceph-gitops-repo" \
    -v "${CONFIG_PATH}:/etc/ceph-gitops/server-config.yml:ro" \
    --entrypoint ceph-gitops-server \
    ceph-gitops-server-test \
    -c /etc/ceph-gitops/server-config.yml

echo "=== 3. Waiting for health check ==="
elapsed=0
until curl -sf "http://localhost:${SERVER_PORT}/api/v1/health" > /dev/null 2>&1; do
    sleep 1
    elapsed=$((elapsed + 1))
    if [ "$elapsed" -ge "$MAX_WAIT" ]; then
        echo "FAIL: Server did not become healthy within ${MAX_WAIT}s"
        docker logs "$CONTAINER_NAME"
        exit 1
    fi
done
echo "Server healthy after ${elapsed}s"

echo "=== 4. Sending test event ==="
TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%S.000000+00:00")
RESPONSE=$(curl -sf -X POST "http://localhost:${SERVER_PORT}/api/v1/events" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer ci-test-token" \
    -d '{
        "agent_hostname": "ci-test-agent",
        "events": [{
            "cluster_name": "ci-test-cluster",
            "cluster_fsid": "00000000-0000-0000-0000-000000000001",
            "timestamp": "'"${TIMESTAMP}"'",
            "entity": "client.admin",
            "command": "ceph config set global log_to_file true",
            "event_type": "config",
            "scope": "global",
            "description": "config set global log_to_file = true",
            "source": "audit_channel",
            "agent_hostname": "ci-test-agent"
        }]
    }')

echo "Response: $RESPONSE"

ACCEPTED=$(echo "$RESPONSE" | python3 -c "import sys,json; print(json.load(sys.stdin)['accepted'])")
if [ "$ACCEPTED" != "1" ]; then
    echo "FAIL: Expected accepted=1, got accepted=${ACCEPTED}"
    docker logs "$CONTAINER_NAME"
    exit 1
fi
echo "Event accepted successfully"

echo "=== 5. Verifying git commit ==="
sleep 2  # give server a moment to finish the commit

LAST_COMMIT=$(docker exec "$CONTAINER_NAME" \
    git -C /data/ceph-gitops-repo log --oneline -1 --all)
echo "Last commit: $LAST_COMMIT"

if ! echo "$LAST_COMMIT" | grep -qi "config"; then
    echo "FAIL: Expected commit message to contain 'config'"
    docker exec "$CONTAINER_NAME" git -C /data/ceph-gitops-repo log --all --oneline -5
    docker logs "$CONTAINER_NAME"
    exit 1
fi

COMMIT_MSG=$(docker exec "$CONTAINER_NAME" \
    git -C /data/ceph-gitops-repo log -1 --format="%B" --all)
echo "Full commit message:"
echo "$COMMIT_MSG"

if ! echo "$COMMIT_MSG" | grep -q "log_to_file"; then
    echo "FAIL: Commit message missing 'log_to_file'"
    exit 1
fi

echo ""
echo "=== SMOKE TEST PASSED ==="
