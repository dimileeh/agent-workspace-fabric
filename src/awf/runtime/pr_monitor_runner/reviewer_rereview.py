"""Decide whether a reviewer check can wait for a re-review on this head."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ValidationError

from awf.common.github_client_parsing import _rollup_check_failure_conclusion
from awf.runtime.pr_monitor import CheckState, CheckTiming, MonitorState, PRStatus
from awf.runtime.pr_monitor_runner.reviewer_settle import (
    _normalize_non_check_reviewer_identity,
    _reviewer_has_visible_check,
    _visible_check_identities,
)
from awf.runtime.pr_monitor_runner.thread_disposition import read_item_disposition


def _app_identity(check: CheckTiming) -> str:
    return _normalize_non_check_reviewer_identity(
        check.app_slug or check.app_name or check.creator_login
    )


class ReviewerCheck(BaseModel, frozen=True):
    """Original failed check run and the context a rerun must match."""

    run_id: str
    name: str
    app: str
    completed_at: AwareDatetime

    def matches(self, check: CheckTiming) -> bool:
        return (
            bool(check.check_run_id)
            and self.name == check.name
            and self.app == _app_identity(check)
        )


class ReviewerRereviewRequest(BaseModel, frozen=True):
    """The durable per-head reservation and its original check evidence."""

    requested_at: AwareDatetime
    deadline: AwareDatetime
    checks: tuple[ReviewerCheck, ...]
    pending_run_ids: tuple[str, ...]
    status: Literal["reserved", "waiting", "completed", "expired", "send_failed"] = "reserved"

    @classmethod
    def read(cls, raw: str | None) -> ReviewerRereviewRequest | None:
        if raw is None:
            return None
        try:
            return cls.model_validate_json(raw)
        except ValidationError:
            # An unreadable reservation still occupies its key.
            return None


def eligible_request(
    status: PRStatus,
    state: MonitorState,
    reviewer: str,
    configured_reviewers: Collection[str],
    *,
    now: datetime,
    wait_seconds: float,
) -> ReviewerRereviewRequest | None:
    """Require a current failed check and a later, still-live AWF resolution."""
    if (
        status.check_state != CheckState.FAILURE
        or status.checks_head_sha != status.head_sha
        or status.checks_truncated
        or not status.head_ref_events_known
        or not status.unresolved_thread_authors_known
    ):
        return None
    if any(
        _normalize_non_check_reviewer_identity(thread.author) == reviewer
        for thread in (
            *status.unresolved_inline_threads,
            *status.outdated_unresolved_inline_threads,
        )
    ):
        return None

    resolutions = (
        read_item_disposition(state, thread_id)
        for thread_id, author in status.resolved_thread_authors
        if _normalize_non_check_reviewer_identity(author) == reviewer
    )
    latest_resolution = max(
        (
            record.resolved_at
            for record in resolutions
            if record is not None
            and record.resolved
            and record.reply_comment_id is not None
            and record.resolved_at is not None
            and record.resolved_at <= now.timestamp()
        ),
        default=None,
    )
    if latest_resolution is None:
        return None

    # A replacement run is identifiable by context and app when that pair is unique.
    contexts = Counter(
        (check.name, _app_identity(check)) for check in status.checks if check.check_run_id
    )
    checks = tuple(
        ReviewerCheck(
            run_id=check.check_run_id,
            name=check.name,
            app=_app_identity(check),
            completed_at=check.completed_at,
        )
        for check in status.checks
        if check.check_run_id
        and contexts[check.name, _app_identity(check)] == 1
        and check.completed_at is not None
        and check.status == "COMPLETED"
        and _rollup_check_failure_conclusion(check) is not None
        and check.completed_at.timestamp() < latest_resolution
        and (
            status.latest_head_ref_event_at is None
            or status.latest_head_ref_event_at < check.completed_at
        )
        and _reviewer_owns_check(check, reviewer, configured_reviewers)
    )
    if not checks:
        return None
    return ReviewerRereviewRequest(
        requested_at=now,
        deadline=now + timedelta(seconds=wait_seconds),
        checks=checks,
        pending_run_ids=tuple(check.run_id for check in checks),
    )


def _reviewer_owns_check(
    check: CheckTiming, reviewer: str, configured_reviewers: Collection[str]
) -> bool:
    # Visible names can overlap with job names. The publishing app/creator
    # must agree, and the combined metadata must identify a single reviewer.
    visible = _visible_check_identities((check,))
    return _reviewer_has_visible_check(
        reviewer, visible_identities=frozenset({_app_identity(check)})
    ) and [
        login
        for login in configured_reviewers
        if _reviewer_has_visible_check(login, visible_identities=visible)
    ] == [reviewer]


def advance_request(
    request: ReviewerRereviewRequest, status: PRStatus, *, now: datetime
) -> ReviewerRereviewRequest:
    """Record completed reruns and close the wait at the original deadline."""
    if request.status not in {"reserved", "waiting"}:
        return request
    ref_event_at = status.latest_head_ref_event_at
    # A whole-second ref event can follow the failed run even when its timestamp
    # precedes the fractional request time, including a push back to the same SHA.
    if ref_event_at is not None and any(
        ref_event_at > check.completed_at for check in request.checks
    ):
        return request.model_copy(update={"status": "completed", "pending_run_ids": ()})
    pending = request.pending_run_ids
    if status.checks_head_sha == status.head_sha:
        # GitHub reports whole seconds. A new result in the request second
        # can count if it is strictly newer than the pre-request observation.
        request_second = request.requested_at.replace(microsecond=0)
        contexts = Counter((check.name, _app_identity(check)) for check in status.checks)
        pending = tuple(
            original.run_id
            for original in request.checks
            if original.run_id in pending
            and not any(
                original.matches(check)
                and (
                    check.check_run_id == original.run_id
                    # Only a complete rollup can establish a unique replacement.
                    or (not status.checks_truncated and contexts[original.name, original.app] == 1)
                )
                and check.status == "COMPLETED"
                and check.conclusion
                and check.completed_at is not None
                and check.completed_at > original.completed_at
                and request_second <= check.completed_at <= min(now, request.deadline)
                for check in status.checks
            )
        )
    if not pending:
        return request.model_copy(update={"status": "completed", "pending_run_ids": ()})
    if now >= request.deadline:
        return request.model_copy(update={"status": "expired", "pending_run_ids": pending})
    if pending != request.pending_run_ids:
        return request.model_copy(update={"pending_run_ids": pending})
    return request


def rereview_decision_status(
    status: PRStatus, requests: Collection[ReviewerRereviewRequest]
) -> tuple[PRStatus, datetime | None]:
    """Hold only matching runs and retain authoritative rollup state."""
    if not requests:
        return status, None
    # Requests are keyed by PR head. The hold survives rollup gaps, while
    # advance_request requires a current-head rollup to accept a rerun result.
    pending = tuple(
        check
        for request in requests
        for check in request.checks
        if check.run_id in request.pending_run_ids
    )
    held_ids = {
        check.check_run_id
        for check in status.checks
        if any(original.matches(check) for original in pending)
    }
    # A rollup fallback (including an Actions URL) only proves a failure on
    # the rollup's commit. The Actions run listing is scoped to the PR head.
    current_rollup = status.checks_head_sha == status.head_sha
    failures = []
    for failure in status.ci_failures:
        if failure.from_actions_listing:
            if (
                current_rollup
                and not status.checks_truncated
                and failure.actions_checks
                and all(check.check_run_id in held_ids for check in failure.actions_checks)
            ):
                continue
        elif not current_rollup:
            continue
        elif failure.check_run_id in held_ids:
            # The first rollup check named the shared log. If another job in
            # that workflow still needs repair, surface the log under its name.
            remaining = next(
                (check for check in failure.actions_checks if check.check_run_id not in held_ids),
                None,
            )
            if remaining is None:
                continue
            failure = replace(
                failure,
                name=remaining.name,
                conclusion=_rollup_check_failure_conclusion(remaining) or failure.conclusion,
                check_run_id=remaining.check_run_id,
            )
        failures.append(failure)
    other_rollup_failure = current_rollup and any(
        _rollup_check_failure_conclusion(check) is not None and check.check_run_id not in held_ids
        for check in status.checks
    )
    deadline = (
        None if failures or other_rollup_failure else min(request.deadline for request in requests)
    )
    return replace(status, ci_failures=tuple(failures)), deadline
