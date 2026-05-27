#!/usr/bin/env bash
# integration-test.sh — End-to-end integration test for ceph-gitops pipeline
#
# Usage:
#   sudo bash scripts/integration-test.sh run       # Fire ceph write commands
#   sudo bash scripts/integration-test.sh verify    # Check commits appeared
#   sudo bash scripts/integration-test.sh merge     # PR lifecycle: create → merge → cleanup
#   sudo bash scripts/integration-test.sh rollback  # Undo all cluster changes
#
# Requires: running ceph-gitops-agent + ceph-gitops-server, ceph CLI access

set -uo pipefail

# ── Constants ────────────────────────────────────────────────────────────────
TEST_PREFIX="gitops-test"
TEST_POOL="${TEST_PREFIX}-pool"
TEST_CRUSH_RULE="${TEST_PREFIX}-rule"
TEST_AUTH_ENTITY="client.${TEST_PREFIX}"
TEST_SUBVOL="${TEST_PREFIX}-subvol"
TEST_FS="cephfs-ha"

DEDUP_SLEEP=6  # seconds between commands (exceeds 5s dedup window)

SERVER_API="http://localhost:8080/api/v1"
GIT_CMD="sudo podman exec ceph-gitops-server git -C /data/ceph-gitops-repo"
PENDING_BRANCH="changes/pending"

GITHUB_REPO="${GITHUB_REPO:?GITHUB_REPO must be set to owner/repo (e.g. acme/ceph-prod)}"
GITHUB_OWNER="${GITHUB_REPO%%/*}"
GITHUB_API="https://api.github.com/repos/${GITHUB_REPO}"

STATE_DIR="/tmp"
BASELINE_FILE="${STATE_DIR}/gitops-test-baseline-sha"
TIMESTAMP_FILE="${STATE_DIR}/gitops-test-run-timestamp"

# ── Colors ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'  # No Color

# ── Counters ─────────────────────────────────────────────────────────────────
PASS_COUNT=0
FAIL_COUNT=0
STEP=0

# ── Helpers ──────────────────────────────────────────────────────────────────
log_step() {
    STEP=$((STEP + 1))
    echo -e "${CYAN}[${STEP}]${NC} ${BOLD}$1${NC}"
}

log_info() {
    echo -e "    ${YELLOW}→${NC} $1"
}

log_ok() {
    echo -e "    ${GREEN}✓${NC} $1"
}

log_err() {
    echo -e "    ${RED}✗${NC} $1"
}

run_ceph() {
    log_info "sudo ceph $*"
    sudo ceph "$@" 2>&1
}

safe_ceph() {
    # Run ceph command, return 0 even on failure (for rollback idempotency)
    log_info "sudo ceph $*"
    sudo ceph "$@" 2>&1 || true
}

sleep_dedup() {
    echo -e "    ${YELLOW}…${NC} waiting ${DEDUP_SLEEP}s (dedup window)"
    sleep "$DEDUP_SLEEP"
}

check_pass() {
    PASS_COUNT=$((PASS_COUNT + 1))
    echo -e "  ${GREEN}PASS${NC}  $1"
}

check_fail() {
    FAIL_COUNT=$((FAIL_COUNT + 1))
    echo -e "  ${RED}FAIL${NC}  $1"
}

get_auth_token() {
    sudo grep CEPH_GITOPS_TOKEN /etc/ceph-gitops/server.env | cut -d= -f2
}

get_github_token() {
    sudo grep GITHUB_TOKEN /etc/ceph-gitops/server.env | cut -d= -f2
}

get_commits_since_baseline() {
    local baseline
    baseline=$(cat "$BASELINE_FILE" 2>/dev/null || echo "")
    if [ -z "$baseline" ]; then
        $GIT_CMD log --oneline main.."$PENDING_BRANCH" 2>/dev/null
    else
        $GIT_CMD log --oneline "${baseline}..${PENDING_BRANCH}" 2>/dev/null
    fi
}

# ── Phase: run ───────────────────────────────────────────────────────────────
phase_run() {
    set -e
    echo -e "\n${BOLD}═══ Integration Test: RUN phase ═══${NC}\n"

    # Pre-flight checks
    log_step "Pre-flight checks"

    if ! curl -sf "${SERVER_API}/health" >/dev/null 2>&1; then
        log_err "Server health check failed (${SERVER_API}/health)"
        exit 1
    fi
    log_ok "Server is healthy"

    if ! sudo systemctl is-active --quiet ceph-gitops-agent; then
        log_err "ceph-gitops-agent is not running"
        exit 1
    fi
    log_ok "Agent is running"

    local containers
    containers=$(sudo podman ps --format '{{.Names}}' 2>/dev/null || true)
    if ! echo "$containers" | grep -q ceph-gitops-server; then
        log_err "Server container not running"
        exit 1
    fi
    log_ok "Server container is running"

    # Record baseline
    log_step "Recording baseline"
    local baseline
    baseline=$($GIT_CMD rev-parse "$PENDING_BRANCH" 2>/dev/null || \
               $GIT_CMD rev-parse main 2>/dev/null || echo "")
    echo "$baseline" > "$BASELINE_FILE"
    log_ok "Baseline SHA: ${baseline:0:8}"

    # ── CONFIG commands ──────────────────────────────────────────────────
    log_step "CONFIG: ceph config set global osd_max_backfills 2"
    run_ceph config set global osd_max_backfills 2
    sleep_dedup

    log_step "CONFIG: ceph config set osd osd_recovery_sleep 0.1"
    run_ceph config set osd osd_recovery_sleep 0.1
    sleep_dedup

    log_step "CONFIG: ceph config set mon debug_ms 1"
    run_ceph config set mon debug_ms 1
    sleep_dedup

    log_step "CONFIG (RGW): ceph config set client.rgw rgw_enable_usage_log true"
    run_ceph config set client.rgw rgw_enable_usage_log true
    sleep_dedup

    # ── POOL commands ────────────────────────────────────────────────────
    log_step "POOL: ceph osd pool create ${TEST_POOL} 16"
    run_ceph osd pool create "$TEST_POOL" 16
    sleep_dedup

    log_step "POOL: ceph osd pool set ${TEST_POOL} size 2"
    run_ceph osd pool set "$TEST_POOL" size 2 --yes-i-really-mean-it
    sleep_dedup

    log_step "POOL: ceph osd pool application enable ${TEST_POOL} rbd"
    run_ceph osd pool application enable "$TEST_POOL" rbd
    sleep_dedup

    # ── OSD commands ─────────────────────────────────────────────────────
    log_step "OSD: ceph osd set noout"
    run_ceph osd set noout
    sleep_dedup

    log_step "OSD: ceph osd set noscrub"
    run_ceph osd set noscrub
    sleep_dedup

    # ── CRUSH commands ───────────────────────────────────────────────────
    log_step "CRUSH: ceph osd crush rule create-replicated ${TEST_CRUSH_RULE} default host"
    run_ceph osd crush rule create-replicated "$TEST_CRUSH_RULE" default host
    sleep_dedup

    # ── MGR commands ─────────────────────────────────────────────────────
    log_step "MGR: ceph mgr module enable alerts"
    run_ceph mgr module enable alerts
    sleep_dedup

    # ── CLUSTER (FS) commands ────────────────────────────────────────────
    log_step "CLUSTER: ceph fs subvolume create ${TEST_FS} ${TEST_SUBVOL}"
    run_ceph fs subvolume create "$TEST_FS" "$TEST_SUBVOL"
    sleep_dedup

    log_step "CLUSTER: ceph fs set ${TEST_FS} allow_standby_replay true"
    run_ceph fs set "$TEST_FS" allow_standby_replay true
    sleep_dedup

    # ── AUTH (negative test — should be filtered) ────────────────────────
    log_step "AUTH (negative test): ceph auth get-or-create ${TEST_AUTH_ENTITY}"
    run_ceph auth get-or-create "$TEST_AUTH_ENTITY" mon 'allow r'
    # no sleep needed — this is the last command

    # Save run timestamp
    date +%s > "$TIMESTAMP_FILE"

    echo -e "\n${BOLD}═══ Run phase complete ═══${NC}"
    echo -e "Fired ${BOLD}14 commands${NC} (13 expected events, 1 filtered auth)"
    echo -e "Wait ~60-90s for agent+server processing, then run:"
    echo -e "  ${CYAN}sudo bash $0 verify${NC}"
}

# ── Phase: verify ────────────────────────────────────────────────────────────
phase_verify() {
    echo -e "\n${BOLD}═══ Integration Test: VERIFY phase ═══${NC}\n"

    # Wait for commits to appear
    log_step "Waiting for commits to appear on ${PENDING_BRANCH}"
    local wait_total=0
    local max_wait=120
    local poll_interval=10
    local commits=""

    while [ "$wait_total" -lt "$max_wait" ]; do
        commits=$(get_commits_since_baseline)
        local count
        count=$(echo "$commits" | grep -c . 2>/dev/null || true)
        if [ "$count" -ge 12 ]; then
            log_ok "Found ${count} commits after ${wait_total}s"
            break
        fi
        log_info "Found ${count}/12 commits, waiting... (${wait_total}/${max_wait}s)"
        sleep "$poll_interval"
        wait_total=$((wait_total + poll_interval))
    done

    commits=$(get_commits_since_baseline)
    local total
    total=$(echo "$commits" | grep -c . 2>/dev/null || true)

    echo -e "\n${BOLD}Commits since baseline:${NC}"
    echo "$commits" | sed 's/^/    /'
    echo ""

    # ── Verification checks ──────────────────────────────────────────────
    log_step "Running verification checks"
    echo ""

    # V1: total commit count
    if [ "$total" -ge 12 ]; then
        check_pass "V1:  ≥12 commits ($total found)"
    else
        check_fail "V1:  ≥12 commits (only $total found)"
    fi

    # V2: config commits
    local config_count
    config_count=$(echo "$commits" | grep -c "^[a-f0-9]* config(" || true)
    if [ "$config_count" -ge 4 ]; then
        check_pass "V2:  ≥4 config commits ($config_count found)"
    else
        check_fail "V2:  ≥4 config commits (only $config_count found)"
    fi

    # V3: pool commits
    local pool_count
    pool_count=$(echo "$commits" | grep -c "^[a-f0-9]* pool(" || true)
    if [ "$pool_count" -ge 2 ]; then
        check_pass "V3:  ≥2 pool commits ($pool_count found)"
    else
        check_fail "V3:  ≥2 pool commits (only $pool_count found)"
    fi

    # V4: osd commits
    local osd_count
    osd_count=$(echo "$commits" | grep -c "^[a-f0-9]* osd(" || true)
    if [ "$osd_count" -ge 2 ]; then
        check_pass "V4:  ≥2 osd commits ($osd_count found)"
    else
        check_fail "V4:  ≥2 osd commits (only $osd_count found)"
    fi

    # V5: crush commits
    local crush_count
    crush_count=$(echo "$commits" | grep -c "^[a-f0-9]* crush(" || true)
    if [ "$crush_count" -ge 1 ]; then
        check_pass "V5:  ≥1 crush commit ($crush_count found)"
    else
        check_fail "V5:  ≥1 crush commit ($crush_count found)"
    fi

    # V6: mgr commits
    local mgr_count
    mgr_count=$(echo "$commits" | grep -c "^[a-f0-9]* mgr(" || true)
    if [ "$mgr_count" -ge 1 ]; then
        check_pass "V6:  ≥1 mgr commit ($mgr_count found)"
    else
        check_fail "V6:  ≥1 mgr commit ($mgr_count found)"
    fi

    # V7: cluster commits (fs subvolume / fs set)
    local cluster_count
    cluster_count=$(echo "$commits" | grep -c "^[a-f0-9]* cluster(" || true)
    if [ "$cluster_count" -ge 1 ]; then
        check_pass "V7:  ≥1 cluster commit ($cluster_count found)"
    else
        check_fail "V7:  ≥1 cluster commit ($cluster_count found)"
    fi

    # V8: no auth commits (negative test)
    local auth_count
    auth_count=$(echo "$commits" | grep -c "^[a-f0-9]* auth(" || true)
    if [ "$auth_count" -eq 0 ]; then
        check_pass "V8:  0 auth commits (negative test)"
    else
        check_fail "V8:  0 auth commits ($auth_count found — filter broken!)"
    fi

    # V9-V15: specific content in commit messages
    local full_log
    full_log=$($GIT_CMD log --format="%s" "$(cat "$BASELINE_FILE" 2>/dev/null || echo main)..${PENDING_BRANCH}" 2>/dev/null || \
               $GIT_CMD log --format="%s" "main..${PENDING_BRANCH}" 2>/dev/null)

    for pair in \
        "V9:osd_max_backfills" \
        "V10:rgw_enable_usage_log" \
        "V11:${TEST_POOL}" \
        "V12:noout" \
        "V13:${TEST_CRUSH_RULE}" \
        "V14:alerts" \
        "V15:allow_standby_replay"; do
        local label="${pair%%:*}"
        local keyword="${pair#*:}"
        if echo "$full_log" | grep -qi "$keyword"; then
            check_pass "${label}: '${keyword}' found in commit messages"
        else
            check_fail "${label}: '${keyword}' NOT found in commit messages"
        fi
    done

    # Summary
    echo ""
    echo -e "${BOLD}═══ Verify Summary ═══${NC}"
    echo -e "  ${GREEN}PASS: ${PASS_COUNT}${NC}  ${RED}FAIL: ${FAIL_COUNT}${NC}"

    if [ "$FAIL_COUNT" -gt 0 ]; then
        echo -e "\n${RED}Some checks failed. Review commits above.${NC}"
        return 1
    else
        echo -e "\n${GREEN}All checks passed!${NC}"
        echo -e "Next: ${CYAN}sudo bash $0 merge${NC}"
        return 0
    fi
}

# ── Phase: merge ─────────────────────────────────────────────────────────────
phase_merge() {
    echo -e "\n${BOLD}═══ Integration Test: MERGE phase ═══${NC}\n"

    local auth_token github_token
    auth_token=$(get_auth_token)
    github_token=$(get_github_token)

    if [ -z "$github_token" ]; then
        log_err "GITHUB_TOKEN not found in /etc/ceph-gitops/server.env"
        return 1
    fi

    # Step 1: Trigger PR creation
    log_step "Triggering PR creation"
    local pr_response
    pr_response=$(curl -sf -X POST "${SERVER_API}/trigger-pr" \
        -H "Authorization: Bearer ${auth_token}" \
        -H "Content-Type: application/json" \
        -d '{}' 2>&1) || true
    log_info "Response: $pr_response"

    # Wait for push + PR creation
    log_info "Waiting 15s for PR to be created..."
    sleep 15

    # Step 2: Find the open PR
    log_step "Finding open PR for ${PENDING_BRANCH}"
    local pr_json pr_number pr_url
    pr_json=$(curl -sf \
        -H "Authorization: token ${github_token}" \
        "${GITHUB_API}/pulls?head=${GITHUB_OWNER}:${PENDING_BRANCH}&state=open" 2>&1)

    pr_number=$(echo "$pr_json" | python3 -c "
import sys, json
prs = json.load(sys.stdin)
if prs:
    print(prs[0]['number'])
else:
    print('')
" 2>/dev/null)

    if [ -z "$pr_number" ]; then
        log_err "No open PR found for ${PENDING_BRANCH}"
        log_info "Checking all open PRs..."
        curl -sf -H "Authorization: token ${github_token}" \
            "${GITHUB_API}/pulls?state=open" | \
            python3 -c "import sys,json; [print(f'  #{p[\"number\"]}: {p[\"head\"][\"ref\"]} -> {p[\"base\"][\"ref\"]}') for p in json.load(sys.stdin)]" 2>/dev/null
        return 1
    fi

    pr_url=$(echo "$pr_json" | python3 -c "import sys,json; print(json.load(sys.stdin)[0]['html_url'])" 2>/dev/null)
    log_ok "Found PR #${pr_number}: ${pr_url}"

    # Step 3: Squash-merge the PR
    log_step "Squash-merging PR #${pr_number}"
    local merge_response merge_status
    merge_response=$(curl -s -w "\n%{http_code}" \
        -X PUT \
        -H "Authorization: token ${github_token}" \
        -H "Content-Type: application/json" \
        -d "{\"merge_method\": \"squash\", \"commit_title\": \"integration-test: squash merge PR #${pr_number}\"}" \
        "${GITHUB_API}/pulls/${pr_number}/merge" 2>&1)

    merge_status=$(echo "$merge_response" | tail -1)
    local merge_body
    merge_body=$(echo "$merge_response" | head -n -1)

    if [ "$merge_status" = "200" ]; then
        log_ok "PR #${pr_number} squash-merged successfully"
    else
        log_err "Merge failed (HTTP ${merge_status}): ${merge_body}"
        return 1
    fi

    # Step 4: Delete remote branch (simulates auto-delete-on-merge)
    log_step "Deleting remote branch ${PENDING_BRANCH}"
    local del_status
    del_status=$(curl -s -o /dev/null -w "%{http_code}" \
        -X DELETE \
        -H "Authorization: token ${github_token}" \
        "${GITHUB_API}/git/refs/heads/${PENDING_BRANCH}" 2>&1)

    if [ "$del_status" = "204" ]; then
        log_ok "Remote branch deleted"
    else
        log_info "Delete returned HTTP ${del_status} (may already be gone)"
    fi

    # Step 5: Wait for scheduler to detect merge and recreate branch
    log_step "Waiting for scheduler to detect merge and recreate branch"
    local wait_total=0
    local max_wait=90
    local detected=false

    while [ "$wait_total" -lt "$max_wait" ]; do
        sleep 10
        wait_total=$((wait_total + 10))

        # Check if branch was recreated (local main advanced = squash merge detected)
        local log_output
        log_output=$(sudo podman logs --since "${wait_total}s" ceph-gitops-server 2>&1)

        if echo "$log_output" | grep -q "treating.*as merged"; then
            log_ok "Squash-merge detected after ${wait_total}s"
            detected=true
            break
        fi

        if echo "$log_output" | grep -q "Created pending branch"; then
            log_ok "Pending branch recreated after ${wait_total}s"
            detected=true
            break
        fi

        log_info "Waiting... (${wait_total}/${max_wait}s)"
    done

    if [ "$detected" = false ]; then
        log_err "Scheduler did not detect merge within ${max_wait}s"
        log_info "Recent server logs:"
        sudo podman logs --since 120s ceph-gitops-server 2>&1 | tail -20 | sed 's/^/    /'
        return 1
    fi

    # Step 6: Verify branch state
    log_step "Verifying branch state after merge"

    # Check changes/pending exists and is at main
    local pending_sha main_sha
    pending_sha=$($GIT_CMD rev-parse "$PENDING_BRANCH" 2>/dev/null || echo "missing")
    main_sha=$($GIT_CMD rev-parse main 2>/dev/null)

    if [ "$pending_sha" = "missing" ]; then
        check_fail "M1: changes/pending branch exists"
    elif [ "$pending_sha" = "$main_sha" ]; then
        check_pass "M1: changes/pending recreated at main HEAD"
    else
        # May have new commits already
        check_pass "M1: changes/pending exists (SHA: ${pending_sha:0:8})"
    fi

    # Verify no old commits remain
    local old_commits
    old_commits=$($GIT_CMD log --oneline main.."$PENDING_BRANCH" 2>/dev/null)
    local old_count
    old_count=$(echo "$old_commits" | grep -c . 2>/dev/null || true)
    if [ "$old_count" -eq 0 ] || [ -z "$old_commits" ]; then
        check_pass "M2: No stale commits on fresh branch"
    else
        check_fail "M2: ${old_count} stale commits remain on branch"
    fi

    # Step 7: Fire a new command to verify new commits work
    log_step "Firing test command on fresh branch"
    run_ceph config set global debug_ms 0
    log_info "Waiting 30s for processing..."
    sleep 30

    local new_commits
    new_commits=$($GIT_CMD log --oneline main.."$PENDING_BRANCH" 2>/dev/null)
    if echo "$new_commits" | grep -qi "debug_ms"; then
        check_pass "M3: New commit appeared on fresh branch"
    else
        # Check if it just hasn't arrived yet
        log_info "Waiting 30s more..."
        sleep 30
        new_commits=$($GIT_CMD log --oneline main.."$PENDING_BRANCH" 2>/dev/null)
        if echo "$new_commits" | grep -qi "debug_ms"; then
            check_pass "M3: New commit appeared on fresh branch (delayed)"
        else
            check_fail "M3: New commit did not appear on fresh branch"
        fi
    fi

    # Summary
    echo ""
    echo -e "${BOLD}═══ Merge Summary ═══${NC}"
    echo -e "  ${GREEN}PASS: ${PASS_COUNT}${NC}  ${RED}FAIL: ${FAIL_COUNT}${NC}"

    if [ "$FAIL_COUNT" -gt 0 ]; then
        echo -e "\n${RED}Some checks failed.${NC}"
        return 1
    else
        echo -e "\n${GREEN}Full PR lifecycle verified!${NC}"
        echo -e "Next: ${CYAN}sudo bash $0 rollback${NC}"
        return 0
    fi
}

# ── Phase: rollback ──────────────────────────────────────────────────────────
phase_rollback() {
    echo -e "\n${BOLD}═══ Integration Test: ROLLBACK phase ═══${NC}\n"
    log_info "All commands are idempotent — safe to run multiple times"
    echo ""

    log_step "Removing auth entity"
    safe_ceph auth del "$TEST_AUTH_ENTITY"

    log_step "Resetting fs allow_standby_replay"
    safe_ceph fs set "$TEST_FS" allow_standby_replay false

    log_step "Removing fs subvolume"
    safe_ceph fs subvolume rm "$TEST_FS" "$TEST_SUBVOL"

    log_step "Disabling mgr alerts module"
    safe_ceph mgr module disable alerts

    log_step "Removing CRUSH rule"
    safe_ceph osd crush rule rm "$TEST_CRUSH_RULE"

    log_step "Unsetting OSD noscrub flag"
    safe_ceph osd unset noscrub

    log_step "Unsetting OSD noout flag"
    safe_ceph osd unset noout

    log_step "Removing test pool"
    safe_ceph osd pool rm "$TEST_POOL" "$TEST_POOL" --yes-i-really-really-mean-it

    log_step "Removing RGW config"
    safe_ceph config rm client.rgw rgw_enable_usage_log

    log_step "Removing mon config"
    safe_ceph config rm mon debug_ms

    log_step "Removing osd config"
    safe_ceph config rm osd osd_recovery_sleep

    log_step "Removing global osd_max_backfills config"
    safe_ceph config rm global osd_max_backfills

    log_step "Removing global debug_ms config (from merge phase)"
    safe_ceph config rm global debug_ms

    # Cleanup state files
    log_step "Cleaning up state files"
    rm -f "$BASELINE_FILE" "$TIMESTAMP_FILE"
    log_ok "State files removed"

    echo -e "\n${BOLD}═══ Rollback complete ═══${NC}"
    echo -e "${YELLOW}Note: rollback commands fired as events through the pipeline.${NC}"
    echo -e "${YELLOW}These will appear as additional commits on changes/pending.${NC}"
}

# ── Main ─────────────────────────────────────────────────────────────────────
case "${1:-}" in
    run)      phase_run ;;
    verify)   phase_verify ;;
    merge)    phase_merge ;;
    rollback) phase_rollback ;;
    *)
        echo "Usage: sudo bash $0 {run|verify|merge|rollback}"
        echo ""
        echo "Phases:"
        echo "  run       Fire ceph write commands across all event types"
        echo "  verify    Check that commits appeared on changes/pending"
        echo "  merge     PR lifecycle: trigger → merge → verify cleanup"
        echo "  rollback  Undo all cluster changes (idempotent)"
        echo ""
        echo "Typical workflow:"
        echo "  sudo bash $0 run"
        echo "  sleep 90"
        echo "  sudo bash $0 verify"
        echo "  sudo bash $0 merge"
        echo "  sudo bash $0 rollback"
        exit 1
        ;;
esac
