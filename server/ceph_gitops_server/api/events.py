"""Event ingestion and management API endpoints."""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass, field

from fastapi import APIRouter, Depends, Header, HTTPException

from .._validation import redact_for_log
from ..constants import COMMAND_TYPE_MAP
from ..models import EventBatch, EventResponse, StateDump, StateDumpResponse, TriggerDumpRequest

logger = logging.getLogger(__name__)

router = APIRouter()


@dataclass
class AuthContext:
    """Result of token verification."""

    token: str = ""
    authorized_fsids: set[str] = field(default_factory=set)
    auth_disabled: bool = False


def _verify_token(authorization: str = Header(default="")) -> AuthContext:
    """Verify the bearer token and return an AuthContext.

    Uses constant-time comparison to prevent timing side-channels.
    """
    from ..main import get_app_state

    state = get_app_state()
    token_map = state.token_to_fsids_map

    if not token_map:
        return AuthContext(auth_disabled=True)

    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")

    token = authorization[7:]

    # Constant-time comparison: iterate all known tokens so timing
    # does not leak which (if any) token prefix matched.
    matched_fsids = None
    for known_token, known_fsids in token_map.items():
        if hmac.compare_digest(known_token, token):
            matched_fsids = known_fsids
            break

    if matched_fsids is None:
        raise HTTPException(status_code=401, detail="Invalid token")

    return AuthContext(token=token, authorized_fsids=matched_fsids)


@router.post("/events", response_model=EventResponse)
async def receive_events(
    batch: EventBatch,
    auth: AuthContext = Depends(_verify_token),
) -> EventResponse:
    """Receive a batch of events from an agent."""
    from ..main import get_app_state

    state = get_app_state()

    # Rate-limit check (per-token)
    if not auth.auth_disabled and not state.rate_limiter.check(auth.token, len(batch.events)):
        raise HTTPException(status_code=429, detail="Rate limit exceeded", headers={"Retry-After": "60"})

    # Validate FSIDs in the batch against configured clusters and token authorization
    batch_fsids = {e.cluster_fsid for e in batch.events if e.cluster_fsid}
    for fsid in batch_fsids:
        if state.config.get_cluster_by_fsid(fsid) is None:
            raise HTTPException(
                status_code=403,
                detail=f"Unknown cluster FSID: {fsid}",
            )
        if not auth.auth_disabled and fsid not in auth.authorized_fsids:
            raise HTTPException(
                status_code=403,
                detail=f"Token not authorized for cluster FSID: {fsid}",
            )

    accepted = 0
    deduplicated = 0
    skipped = 0
    errors: list[str] = []

    for event in batch.events:
        # Fill in agent hostname if not set on the event
        if not event.agent_hostname and batch.agent_hostname:
            event.agent_hostname = batch.agent_hostname

        # Validate event type
        event.validate_event_type()

        # Defense-in-depth: only accept commands matching the write-op allowlist
        cmd_body = event.command.removeprefix("ceph").strip()
        if not any(cmd_body.startswith(prefix) for prefix in COMMAND_TYPE_MAP):
            logger.debug("Skipping non-write command: %s", redact_for_log(event.command))
            skipped += 1
            continue

        # Deduplication check
        if state.dedup.is_duplicate(event):
            deduplicated += 1
            continue

        try:
            async with state.git_lock:
                # Ensure pending branch exists (sync detects merged PRs)
                state.git_manager.ensure_pending_branch(sync=True)

                # Commit the event
                commit_sha = state.git_manager.commit_event(event)

            # Record stats
            state.scheduler.record_event(
                event.cluster_name,
                event.event_type,
                event.entity,
            )

            # Send real-time notification (fire and forget)
            try:
                await state.notifier.notify_change(event, commit_sha)
            except Exception:
                logger.warning("Failed to send change notification", exc_info=True)

            logger.info(
                "Committed: %s — %s [%s]",
                event.event_type,
                redact_for_log(event.description),
                redact_for_log(event.command),
            )
            accepted += 1

        except Exception as e:
            logger.error("Failed to process event: %s", e, exc_info=True)
            errors.append("Internal error processing event")

    logger.debug(
        "Processed batch: %d accepted, %d deduplicated, %d skipped, %d errors",
        accepted,
        deduplicated,
        skipped,
        len(errors),
    )

    return EventResponse(
        accepted=accepted,
        deduplicated=deduplicated,
        skipped=skipped,
        errors=errors,
    )


@router.post("/trigger-pr")
async def trigger_pr(
    auth: AuthContext = Depends(_verify_token),
) -> dict:
    """Manually trigger PR creation.

    This is a global action (creates a PR from all pending commits),
    not scoped to a specific cluster FSID. Any valid token can trigger it.
    """
    from ..main import get_app_state

    state = get_app_state()

    async with state.git_lock:
        result = await state.scheduler.trigger_pr()
    return result


@router.post("/trigger-dump")
async def trigger_dump(
    request: TriggerDumpRequest,
    _auth: AuthContext = Depends(_verify_token),
) -> dict:
    """Manually trigger a full state dump (now agent-driven, kept for compat)."""
    return {"status": "ok", "message": "State dumps are now agent-driven. Use the agent's schedule or send a POST to /api/v1/state-dumps."}


@router.post("/defaults-dumps", response_model=StateDumpResponse)
async def receive_defaults_dump(
    dump: StateDump,
    auth: AuthContext = Depends(_verify_token),
) -> StateDumpResponse:
    """Receive a defaults dump from an agent, commit to the defaults branch."""
    from ..main import get_app_state

    state = get_app_state()

    # Validate cluster FSID
    if state.config.get_cluster_by_fsid(dump.cluster_fsid) is None:
        raise HTTPException(
            status_code=403,
            detail=f"Unknown cluster FSID: {dump.cluster_fsid}",
        )
    if not auth.auth_disabled and dump.cluster_fsid not in auth.authorized_fsids:
        raise HTTPException(
            status_code=403,
            detail=f"Token not authorized for cluster FSID: {dump.cluster_fsid}",
        )

    try:
        async with state.git_lock:
            # Switch to the dedicated defaults branch
            state.git_manager.ensure_defaults_branch()

            # Write files and commit only if changed
            committed = state.defaults_dumper.write_and_commit(dump.data)

            if committed:
                state.git_manager.push("defaults")
                logger.info("Defaults dump from %s committed and pushed", dump.agent_hostname)

            # Switch back to pending branch for subsequent event commits
            state.git_manager.ensure_pending_branch()

        if committed:
            return StateDumpResponse(
                accepted=True,
                committed=True,
                message="Defaults committed",
            )
        else:
            logger.info("Defaults dump from %s: no changes", dump.agent_hostname)
            return StateDumpResponse(
                accepted=True,
                committed=False,
                message="No changes detected",
            )

    except Exception as e:
        logger.error("Failed to process defaults dump: %s", e, exc_info=True)
        # Try to switch back to pending branch even on error
        try:
            async with state.git_lock:
                state.git_manager.ensure_pending_branch()
        except Exception:
            pass
        return StateDumpResponse(
            accepted=False,
            committed=False,
            message="Internal error processing defaults dump",
        )


@router.post("/state-dumps", response_model=StateDumpResponse)
async def receive_state_dump(
    dump: StateDump,
    auth: AuthContext = Depends(_verify_token),
) -> StateDumpResponse:
    """Receive a state dump from an agent, diff against HEAD, commit if changed."""
    from ..main import get_app_state

    state = get_app_state()

    # Validate cluster FSID
    if state.config.get_cluster_by_fsid(dump.cluster_fsid) is None:
        raise HTTPException(
            status_code=403,
            detail=f"Unknown cluster FSID: {dump.cluster_fsid}",
        )
    if not auth.auth_disabled and dump.cluster_fsid not in auth.authorized_fsids:
        raise HTTPException(
            status_code=403,
            detail=f"Token not authorized for cluster FSID: {dump.cluster_fsid}",
        )

    try:
        async with state.git_lock:
            # Route state dumps to the dedicated state branch (not the pending PR branch)
            state.git_manager.ensure_state_branch()

            # Write files and commit only if changed
            committed = state.state_dumper.write_and_commit(dump.data)

            if committed:
                # Push state branch to remote
                state.git_manager.push("state")
                logger.info("State dump from %s committed", dump.agent_hostname)

            # Switch back to pending branch for subsequent event commits
            state.git_manager.ensure_pending_branch()

        if committed:
            return StateDumpResponse(
                accepted=True,
                committed=True,
                message="State dump committed",
            )
        else:
            logger.info("State dump from %s: no changes", dump.agent_hostname)
            return StateDumpResponse(
                accepted=True,
                committed=False,
                message="No changes detected",
            )

    except Exception as e:
        logger.error("Failed to process state dump: %s", e, exc_info=True)
        return StateDumpResponse(
            accepted=False,
            committed=False,
            message="Internal error processing state dump",
        )
