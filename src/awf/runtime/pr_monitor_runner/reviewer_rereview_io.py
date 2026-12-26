"""Reserve and send reviewer re-review requests from the shared PR monitor."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from awf.common.audit import redact_audit_value
from awf.common.forge_errors import ForgeClientError
from awf.common.github_client import RepoRef
from awf.common.github_transient import GitHubErrorDisposition, github_error_disposition
from awf.db.enums import WorkspaceStatus
from awf.db.repositories import WorkspaceEventCreate, WorkspaceRepository
from awf.runtime.logs import WorkspaceLogSink
from awf.runtime.monitor_state_keys import _reviewer_rereview_key
from awf.runtime.pr_monitor import MonitorState, PRStatus
from awf.runtime.pr_monitor_runner.lifecycle import _superseded_monitor_owner
from awf.runtime.pr_monitor_runner.logging import _log
from awf.runtime.pr_monitor_runner.reviewer_rereview import (
    ReviewerRereviewRequest,
    advance_request,
    eligible_request,
    rereview_decision_status,
)

REVIEWER_REREVIEW_REQUESTED = "REVIEWER_REREVIEW_REQUESTED"
REVIEWER_REREVIEW_WAIT_EXPIRED = "REVIEWER_REREVIEW_WAIT_EXPIRED"
REVIEWER_REREVIEW_SEND_FAILED = "REVIEWER_REREVIEW_SEND_FAILED"


async def observe_reviewer_rereview(
    runner: Any,
    *,
    workspace_id: str,
    repo: RepoRef,
    status: PRStatus,
    state: MonitorState,
    monitor_log: WorkspaceLogSink | None,
) -> tuple[PRStatus, datetime | None]:
    """Advance reservations and return the view used by the CI decision gates."""
    config = runner._config
    if (
        not config.reviewer_rereview_comments
        or config.reviewer_rereview_wait_seconds <= 0
        or status.merged
        or status.closed
        or status.base_ref_drifted
        or status.unsynchronized_remote_head_sha is not None
    ):
        return status, None

    now = runner._deps.now()
    waiting: list[ReviewerRereviewRequest] = []

    async def write(
        reviewer: str,
        key: str,
        request: ReviewerRereviewRequest,
        *,
        reason: str | None = None,
        delivery: str | None = None,
        forge_reason: str | None = None,
    ) -> bool:
        payload: dict[str, object] = redact_audit_value(
            {
                "pr_number": status.number,
                "head_sha": status.head_sha,
                "reviewer": reviewer,
                "checks": [check.model_dump(mode="json") for check in request.checks],
                "requested_at": request.requested_at.isoformat(),
                "deadline": request.deadline.isoformat(),
                "observed_at": runner._deps.now().isoformat(),
            }
        )
        if delivery is not None:
            payload["delivery"] = delivery
        if forge_reason is not None:
            payload["forge_reason_code"] = forge_reason
        event = (
            WorkspaceEventCreate(
                event_type=f"workspace.{reason.lower()}", reason_code=reason, payload=payload
            )
            if reason is not None
            else None
        )
        if not await _save_request(runner, workspace_id, status.number, state, key, request, event):
            return False
        if event is not None:
            log_fields = {"workspace_id": workspace_id, "reason_code": reason, **payload}
            event_name = event.event_type.removeprefix("workspace.")
            _log.info(f"monitor.{event_name}", **log_fields)
            await runner._write_monitor_log(
                monitor_log, {"event": f"monitor.{event_name}", **log_fields}
            )
        return True

    for reviewer, body in config.reviewer_rereview_comments.items():
        key = _reviewer_rereview_key(
            pr_number=status.number, head_sha=status.head_sha, reviewer=reviewer
        )

        if key not in state.threads_addressed_ids:
            proposal = eligible_request(
                status,
                state,
                reviewer,
                config.reviewer_rereview_comments,
                now=now,
                wait_seconds=config.reviewer_rereview_wait_seconds,
            )
            if proposal is not None and await write(reviewer, key, proposal):
                reason = REVIEWER_REREVIEW_REQUESTED
                delivery = "confirmed"
                forge_reason = None
                try:
                    await runner._deps.gh.post_comment(
                        repo=repo, pr_number=status.number, body=body
                    )
                except ForgeClientError as exc:
                    forge_reason = exc.reason_code
                    disposition = github_error_disposition(
                        operation=exc.operation, stderr=exc.redacted_detail()
                    )
                    if disposition == GitHubErrorDisposition.PERMANENT:
                        reason = REVIEWER_REREVIEW_SEND_FAILED
                        delivery = "rejected"
                    else:
                        delivery = "unconfirmed"
                await write(
                    reviewer,
                    key,
                    proposal.model_copy(
                        update={
                            "status": "send_failed" if delivery == "rejected" else "waiting",
                        }
                    ),
                    reason=reason,
                    delivery=delivery,
                    forge_reason=forge_reason,
                )

        if state.monitor_writes_suppressed:
            return status, None
        request = ReviewerRereviewRequest.read(state.threads_addressed_ids.get(key))
        if request is None:
            continue
        updated = advance_request(request, status, now=runner._deps.now())
        saved = updated == request or await write(
            reviewer,
            key,
            updated,
            reason=REVIEWER_REREVIEW_WAIT_EXPIRED if updated.status == "expired" else None,
        )
        active_request = (
            updated if saved else ReviewerRereviewRequest.read(state.threads_addressed_ids.get(key))
        )
        if active_request is not None and active_request.status in {"reserved", "waiting"}:
            waiting.append(active_request)
    return rereview_decision_status(status, waiting)


async def _save_request(
    runner: Any,
    workspace_id: str,
    pr_number: int,
    state: MonitorState,
    key: str,
    request: ReviewerRereviewRequest,
    event: WorkspaceEventCreate | None,
) -> bool:
    """Write only the reservation under the monitor owner fence and workspace row lock."""
    if state.monitor_writes_suppressed:
        return False
    async with runner._deps.session_factory() as session:
        repo = WorkspaceRepository(session)
        workspace = await repo.get_for_update(workspace_id)
        if (
            workspace is None
            or workspace.status != WorkspaceStatus.monitoring_pr.value
            or workspace.pr_number != pr_number
            or _superseded_monitor_owner(runner, workspace)
        ):
            state.monitor_writes_suppressed = True
            return False
        records = dict(workspace.monitor_threads_addressed or {})
        current = records.get(key)
        if current != state.threads_addressed_ids.get(key):
            if current is None:
                state.threads_addressed_ids.pop(key, None)
            else:
                state.threads_addressed_ids[key] = current
            return False
        records[key] = request.model_dump_json()
        workspace.monitor_threads_addressed = records
        if event is not None:
            await repo.add_events(workspace, events=[event])
        await session.commit()
        state.threads_addressed_ids[key] = records[key]
        return True
