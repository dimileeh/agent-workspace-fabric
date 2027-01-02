"""Wire-shape dataclasses for the PR monitor decision core.

These are the value types the runner assembles after polling GitHub and the
enums describing forge merge/check state. They depend on nothing else in
``awf.runtime.pr_monitor`` (one-directional import), so the pure decision core
in :mod:`awf.runtime.pr_monitor` imports and re-exports them to keep the
historical ``from awf.runtime.pr_monitor import PRStatus`` call sites working
while the core file stays under the maintainability line budget.

``CheckFailureLogResult`` empty-tuple equality
----------------------------------------------
``CheckFailureLogResult`` deliberately equates only the *empty* snapshot to
``()`` (and aligns ``__hash__``) so legacy call sites that still compare forge
fetch results to an empty tuple keep working. The match is asymmetric:
``empty_result == ()`` is ``True`` because ``CheckFailureLogResult.__eq__``
handles the empty tuple, but ``(failure,) == CheckFailureLogResult(...)`` is
``False`` — CPython's ``tuple.__eq__`` returns ``NotImplemented`` for unknown
types and does not reflect into custom classes for non-empty tuples. Compare
``CheckFailureLogResult`` instances directly, or use ``.failures`` / indexing,
rather than expecting general tuple interchangeability.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Literal, overload

# ── Wire-shape dataclasses — what the runner assembles after polling GH ────


class MergeableState(StrEnum):
    MERGEABLE = "MERGEABLE"
    CONFLICTING = "CONFLICTING"
    UNKNOWN = "UNKNOWN"


class MergeStateStatus(StrEnum):
    """GitHub's per-PR merge-state signal. A superset of ``MergeableState``
    that distinguishes the "cleanly mergeable but base has advanced" case
    from "cleanly mergeable and up-to-date" — this distinction is what
    lets the monitor trigger ``SyncBase`` without depending on a local
    rev-list count that can go stale if the worktree's ``origin/<base>``
    ref isn't refreshed each poll.

    Values per GitHub docs — ``behind`` is the one the monitor most
    needs to act on, but ``dirty`` and ``blocked`` also deserve
    dedicated decisions.
    """

    CLEAN = "CLEAN"
    """All good — safe to merge."""
    BEHIND = "BEHIND"
    """Head branch is behind base. Merge base into head and retry."""
    DIRTY = "DIRTY"
    """Merge conflicts that git won't auto-resolve. Abort."""
    BLOCKED = "BLOCKED"
    """Required review / branch-protection gate not met. NotifyHuman."""
    HAS_HOOKS = "HAS_HOOKS"
    """Branch-protection hook pending — treat like BLOCKED."""
    UNSTABLE = "UNSTABLE"
    """Failing but non-required CI — merge would go through but signals noise."""
    UNKNOWN = "UNKNOWN"
    """GitHub still computing state."""


class CheckState(StrEnum):
    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"
    PENDING = "PENDING"
    NEUTRAL = "NEUTRAL"


class ActionsRunsState(StrEnum):
    """Whether every GitHub Actions workflow run for the PR head has completed (#1230)."""

    UNKNOWN = "UNKNOWN"
    """Not fetched, or the fetch failed — wait."""
    PENDING = "PENDING"
    """At least one Actions run for the head is not ``completed`` — wait."""
    SETTLED = "SETTLED"
    """Every Actions run for the head completed, or the head has none — no block."""


DEFAULT_NON_CHECK_REVIEWER_LOGINS: tuple[str, ...] = (
    "greptile-apps",
    "chatgpt-codex-connector",
)


def default_reviewer_rereview_comments() -> dict[str, str]:
    """Return a fresh mapping of default re-review requests by reviewer login."""
    return {"greptile-apps": "@greptileai review"}


@dataclass(frozen=True)
class ReviewThreadComment:
    """One comment inside an inline review thread.

    PR review threads can contain the original bot finding plus follow-up
    replies from humans, bots, or AWF itself. The monitor sends this full
    conversation to the coding agent as evidence instead of deciding locally
    which reply is semantically important.
    """

    comment_id: str | None
    body: str
    author: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    url: str | None = None
    viewer_did_author: bool = False
    """True when the monitor token's identity authored this comment.

    Unmarked identity comments in a review thread are listed for triage (#1272);
    they never re-queue work by themselves. Only a valid disposition marker
    naming the thread is dropped from the status feed as AWF's own reply.
    """
    review_id: str | None = None
    """Forge review id that owns this inline comment, when available.

    GitHub emits both a top-level review body and its inline comments. Keeping
    their structural relationship lets the forge client avoid presenting the
    review summary as a second logical feedback item without inspecting text.
    """


@dataclass(frozen=True)
class ReviewThread:
    """An inline (file + line) review thread.

    The GraphQL id is the node ID used with ``resolveReviewThread``.
    ``body_excerpt`` is short (~400 chars) for legacy call sites; prompts
    prefer ``comments`` when GitHub supplied the full thread history.
    """

    thread_id: str
    path: str | None
    line: int | None
    body_excerpt: str
    author: str | None = None
    is_resolved: bool = False
    comments: tuple[ReviewThreadComment, ...] = ()
    url: str | None = None
    is_outdated: bool = False
    review_context: ReviewComment | None = None
    """Associated top-level review body carried by this bundle anchor.

    GitHub can place independent actionable feedback in a review body alongside
    inline comments. Exactly one live thread from that structural review carries
    the body so the agent sees the complete bundle without receiving a duplicate
    logical item.
    """


@dataclass(frozen=True)
class ReviewComment:
    """A review-level (outside-diff) comment.

    No file/line anchor. Still must be resolved under the review-comment
    gate unless it represents a policy blocker.
    """

    comment_id: str
    body_excerpt: str
    author: str | None = None
    is_resolved: bool = False
    blocks_merge: bool = False
    """True only when this review-level item currently blocks GitHub merge."""
    body: str | None = None
    url: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    state: str | None = None
    source_kind: str = "review"
    viewer_did_author: bool = False


@dataclass(frozen=True)
class CheckFailure:
    """One failing CI check worth surfacing to the coding CLI."""

    name: str
    conclusion: str  # FAILURE / TIMED_OUT / CANCELLED / ACTION_REQUIRED
    log_excerpt: str  # tail of the failing step's log, truncated
    run_id: str | None = None
    failing_commands: tuple[str, ...] = ()
    test_node_ids: tuple[str, ...] = ()
    assertion_snippets: tuple[str, ...] = ()
    error_summaries: tuple[str, ...] = ()
    suggested_repro_commands: tuple[str, ...] = ()
    evidence_warnings: tuple[str, ...] = ()
    check_run_id: str | None = None  # GitHub check node, distinct from the Actions run_id
    from_actions_listing: bool = False  # Confirmed by the Actions run listing for the PR head
    # Keep linked rollup metadata available for attribution and out of diagnostic reprs.
    actions_checks: tuple[CheckTiming, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class CheckFailureLogResult:
    """Failing-check log snapshot plus whether any failing run is still active.

    Empty snapshots compare equal to ``()`` for backward compatibility; see the
    module docstring for the asymmetric equality contract.
    """

    failures: tuple[CheckFailure, ...] = ()
    runs_in_progress: bool = False

    def __iter__(self) -> Iterator[CheckFailure]:
        """Iterate the failing checks in this snapshot."""
        return iter(self.failures)

    def __len__(self) -> int:
        """Return the number of failing checks in this snapshot."""
        return len(self.failures)

    @overload
    def __getitem__(self, index: int) -> CheckFailure:
        """Return the failing check at ``index``."""
        ...

    @overload
    def __getitem__(self, index: slice) -> tuple[CheckFailure, ...]:
        """Return a slice of failing checks."""
        ...

    def __getitem__(self, index: int | slice) -> CheckFailure | tuple[CheckFailure, ...]:
        """Index into the failing checks like a tuple."""
        return self.failures[index]

    def __bool__(self) -> bool:
        """Return whether this snapshot contains any failing checks."""
        return bool(self.failures)

    def __eq__(self, other: object) -> bool:
        """Compare against another snapshot or an empty tuple alias."""
        if isinstance(other, CheckFailureLogResult):
            return (
                self.failures == other.failures and self.runs_in_progress == other.runs_in_progress
            )
        if isinstance(other, tuple) and not other:
            return not self.failures and not self.runs_in_progress
        return NotImplemented

    def __hash__(self) -> int:
        """Hash the snapshot, treating an empty snapshot like ``()``."""
        if not self.failures and not self.runs_in_progress:
            return hash(())
        return hash((self.failures, self.runs_in_progress))


@dataclass(frozen=True)
class CheckTiming:
    """Timing and link metadata for an individual GitHub check/status context."""

    name: str
    status: str | None = None
    conclusion: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    details_url: str | None = None
    app_slug: str | None = None
    app_name: str | None = None
    creator_login: str | None = None
    check_run_id: str | None = None


@dataclass(frozen=True)
class PRStatus:
    """Snapshot of a single PR's state as seen by the runner.

    Assembled from ``gh pr view --json ...`` + a GraphQL call for threads.
    The runner is responsible for populating ``unresolved_*`` with
    already-filtered-for-``isResolved==False`` items.
    """

    number: int
    head_sha: str
    mergeable: MergeableState
    check_state: CheckState
    unresolved_inline_threads: tuple[ReviewThread, ...]
    unresolved_review_comments: tuple[ReviewComment, ...]
    """Outside-diff feedback retained for the address-comments loop.

    Despite the historical field name, this is not GitHub's unresolved review
    thread count. It keeps review bodies and top-level issue comments around so
    monitor state can decide whether each item still needs agent attention.
    Operator logs expose its raw length as ``review_feedback``; they must use
    the state-filtered pending count for ``unresolved_reviews``.
    """
    base_behind_count: int  # commits on base not in head (local rev-list)
    head_ref: str | None = None
    """Current PR head branch reported by the forge for this snapshot."""
    base_ref: str | None = None
    """Current PR base (target) branch reported by the forge for this snapshot.

    ``None`` when the forge payload did not carry one; consumers must treat that
    as "unknown", never as "unchanged"."""
    base_ref_drifted: bool = False
    """The live PR base differs from the workspace's persisted ``branch_base``.

    Derived by the RUNNER (``decide`` stays pure) in
    ``_fetch_status_for_decision``, which is the single place that knows the
    expected base. It matters because merge policy is base-dependent:
    ``auto_merge`` is resolved once at provision time against
    ``workspace.branch_base`` (``monitor.auto_merge.by_base_branch``), so a PR
    retargeted afterwards — e.g. from an auto-merging ``development`` to a
    human-gated ``main`` — would otherwise be merged under the stale branch's
    policy. The default ``False`` means "no drift observed", so an unknown base
    never fabricates a block."""
    blocking_reviews: tuple[ReviewComment, ...] = ()
    """Effective review-level blockers used only for merge gating.
    """
    merge_state_status: MergeStateStatus = MergeStateStatus.UNKNOWN
    """GitHub's authoritative merge-state signal. Combined with
    ``base_behind_count`` to decide whether to run ``SyncBase`` — if
    EITHER says the head is behind, we sync. This protects against a
    stale local worktree ``origin/<base>`` ref (the exact bug that
    shipped PR #335 / #336 as "ready to merge" when they were BEHIND)."""

    ci_failures: tuple[CheckFailure, ...] = ()
    ci_runs_in_progress: bool = False
    checks: tuple[CheckTiming, ...] = ()
    checks_head_sha: str | None = None
    checks_truncated: bool = False
    head_ref_events_known: bool = False
    latest_head_ref_event_at: datetime | None = None
    resolved_thread_authors: tuple[tuple[str, str], ...] = ()
    unresolved_thread_authors_known: bool = True
    no_checks_observed: bool = False
    """Forge authoritatively reported an EMPTY check/status set for this head.

    Set ``True`` only when the client fetched the rollup/commit-statuses and
    that authoritative set was empty — never inferred from ``len(checks)`` (a
    parse/pagination bug or a transient post-push window could empty ``checks``
    while real CI exists). The default ``False`` is the SAFE value ("checks may
    exist → do NOT skip the pending-checks wait"), so a forgotten populate can
    never enable an unsafe no-CI merge. Consumed only by ``decide`` gate 6 in
    combination with ``MonitorConfig.require_ci``."""
    awaiting_required_checks_grace_active: bool = False
    """Within the bounded grace window for required CI that is expected but
    absent on the current head (#655).

    Time-derived and set by the RUNNER (``decide`` stays pure), exactly like
    ``no_checks_observed`` is populated upstream. ``True`` means the head first
    showed "required CI expected but absent" recently enough that the new
    pre-gate-9 gate defers to a bounded ``WaitForCI`` instead of pinging a human;
    once the per-head grace expires the runner flips it ``False`` and gate 9
    escalates. The default ``False`` means "escalate immediately" — so a
    forgotten populate reverts to pre-#655 behavior (a possibly-premature ping),
    never an unsafe merge."""
    unsynchronized_remote_head_sha: str | None = None
    """Remote head-branch tip the forge has not synchronized into the PR (#1167).

    Set by the RUNNER (``decide`` stays pure) when ``git ls-remote`` shows the
    head branch at the commit AWF pushed (the local HEAD) while the PR still
    reports a different ``head_sha``. Every PR field in this snapshot then
    describes the stale head. The default ``None`` means "no stall observed", so
    a forgotten populate reverts to the pre-#1167 behaviour."""
    pr_head_sync_grace_active: bool = False
    """Within the bounded grace window for ``unsynchronized_remote_head_sha``.

    Time-derived by the RUNNER per remote tip, like
    ``awaiting_required_checks_grace_active``. ``True`` → ``decide`` waits
    passively; ``False`` with a stall stamped → it parks for a human."""
    changed_paths: tuple[str, ...] = ()
    closed: bool = False
    merged: bool = False
    merge_commit_sha: str | None = None
    latest_external_review_activity_at: datetime | None = None
    """Most recent external (non-viewer) review activity timestamp used by gating checks."""
    latest_external_review_activity_source: str | None = None
    """Source/type for ``latest_external_review_activity_at`` (for example ``review_thread_comment``)."""
    quiet_period_anchor_at: datetime | None = None
    """Timestamp that anchors the quiet-period timer used by quiet-window evaluation."""
    quiet_period_anchor_source: str | None = None
    """Reason that selected this anchor, used to explain quiet-period restarts."""
    outdated_unresolved_inline_threads: tuple[ReviewThread, ...] = ()
    """Inline threads the forge marks OUTDATED but still NOT resolved (#473).

    Both forge clients drop outdated threads from ``unresolved_inline_threads``
    (the active feed) because the anchor no longer describes the current diff.
    ``isOutdated`` is transport metadata only — never disposition. Merge safety,
    pending totals, and operator logs use the canonical deduplicated view
    (active first, then unique outdated IDs; active wins duplicates). This
    separate feed keeps the outdated breakdown for diagnostics and for the
    outdated-resolution hygiene path that resolves AWF-closed conversations
    after the fix cycle has recorded evidence.
    """
    actions_runs: ActionsRunsState = ActionsRunsState.UNKNOWN
    """Settlement of the GitHub Actions workflow runs for ``head_sha`` (#1230).

    The ``statusCheckRollup`` omits a workflow run that is still queued with zero
    jobs, so a rollup holding only fast third-party checks can report SUCCESS
    while the head's own CI has not started. Populated by the RUNNER in
    ``_fetch_status_for_decision`` from ``gh run list --commit``. The default
    ``UNKNOWN`` is the SAFE value ("wait"), so a forgotten populate never
    certifies. Consumed only by ``decide`` right before the merge-ready gate."""

    @property
    def actions_runs_wait_reason(
        self,
    ) -> Literal["actions_runs_pending", "actions_runs_unknown"] | None:
        """``WaitForCI`` reason while an Actions run for the head may be unsettled (#1230)."""
        if self.actions_runs is ActionsRunsState.SETTLED:
            return None
        if self.actions_runs is ActionsRunsState.PENDING:
            return "actions_runs_pending"
        return "actions_runs_unknown"

    @property
    def canonical_unresolved_inline_threads(self) -> tuple[ReviewThread, ...]:
        """Merge-authoritative unresolved inline threads (active-wins dedupe)."""
        from awf.runtime.feedback_policy import canonical_unresolved_inline_threads as _combine

        return _combine(
            self.unresolved_inline_threads,
            self.outdated_unresolved_inline_threads,
        )
