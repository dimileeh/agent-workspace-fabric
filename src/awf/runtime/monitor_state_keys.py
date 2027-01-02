"""Shared PR monitor persisted-state key helpers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime

# Reserved ``MonitorState.threads_addressed_ids`` key holding the commit-time
# comment-repair provenance chain (#935). Value is a JSON list of
# ``{item_id, item_start_head, head_sha, operation_id}`` records that link the
# remote PR head to local HEAD, one per review item accepted with a commit. Like
# the other ``__awf_…`` reserved keys it is inert to ``decide()``: nothing
# iterates that map's values, and no review item can collide with the name.
_COMMENT_REPAIR_ITEM_PROVENANCE_STATE_KEY = "__awf_comment_repair_unpublished_provenance__"

# Reserved ``MonitorState.threads_addressed_ids`` key: a park left uncommitted
# edits. Its value is the HEAD the park preserved (empty when it could not be
# read); it reaches the workspace row through the run loop's ``_persist_state``
# ahead of the park itself, and the operator-hint resume keeps the row's map
# intact until it drops the key from the row itself. Unlike the other reserved
# keys ``decide()`` reads it: the resume that commits those edits outranks
# SyncBase (PRRT_kwDOSJAM6s63QUyw).
PROVIDER_PARK_STRANDED_EDITS_STATE_KEY = "__awf_provider_park_stranded_edits__"


_PROTECTED_BLOCK_PRESERVED_HEAD_STATE_KEY = "__awf_protected_block_preserved_head__"
"""Reserved ``MonitorState.threads_addressed_ids`` key carrying the preserved
(unpushed) commit SHA of a POST-PR protected-scope pause, so a monitor/worker
restart reconstructs it and the idempotent-push ancestry check avoids a
duplicate push (WS-2 §5). Re-exported by the pure core (``pr_monitor``) so
``decide`` can spot a still-preserved protected commit; the runner re-exports it
from ``remote_repair``."""


_AWAITING_WORKFLOW_SCOPE_STATE_KEY = "__awf_awaiting_workflow_scope__"
"""Reserved ``MonitorState.threads_addressed_ids`` key flagging that the previous
poll's comment repair left the workspace waiting on an operator to grant the
GitHub ``workflow`` token scope. That arm requeues ``AddressComments`` and keeps
the row in ``monitoring_pr`` (it does NOT terminally fail like the sync-base /
CI-repair workflow-scope arms), so the human wait spans polls. ``decide`` never
reads it (it only ever looks up real thread/comment IDs), so — like the preserved
protected-block key — it is inert to the decision core; it exists only to let the
runner keep the awaiting-human attention flag set across those requeued polls
instead of nulling it at the top-of-poll resume clear."""


_PARKED_UNPUBLISHED_REPAIR_STATE_KEY = "__awf_parked_unpublished_repair__"
"""Reserved ``MonitorState.threads_addressed_ids`` key flagging that recovery
parked unattributable unpushed commits for a human (#935). Its value is the park
signature (disposition + local/remote heads) so a re-park of the SAME situation
on a later poll is recognised as the ongoing episode instead of a new one.

Like the workflow-scope key this is inert to ``decide`` (which only looks up real
thread/comment IDs). It exists so the parked wait survives across polls: the
runner keeps the awaiting-human attention flag set at the top-of-poll resume
clear, and the recovery path appends its operator-facing park event once per
distinct situation rather than once per poll."""


_PRE_PUSH_INFRA_FAILURE_STATE_KEY = "__awf_pre_push_infra_failure__"
"""Reserved ``MonitorState.threads_addressed_ids`` key holding the JSON budget
record for repeated infrastructure-signature pre-push validation fix failures
(#1182): signature, attempt count, the PR head it was counted on, and the
preserved evidence. Owned by ``pr_monitor_runner.pre_push_infrastructure_budget``.
Like the park key above it is inert to ``decide``; it lets the comment-repair
arm park for a human, without running agents, once the attempt cap is reached."""


_MERGE_BLOCK_ATTENTION_STATE_KEY = "__awf_merge_block_attention__"
"""Reserved ``MonitorState.threads_addressed_ids`` key flagging that the merge
loop's branch-protection fallback set the awaiting-human attention flag for an
active deterministic merge rejection. That arm records NO sticky blocker (branch
protection can clear externally without a code change), so ``decide`` keeps
returning ``Merge`` every poll. ``decide`` never reads this key (it only looks up
real thread/comment IDs) — like the workflow-scope key, it is inert to the
decision core; it exists only so ``handle_merge_action``'s non-human gate waits
(merge queue, reviewer settle, initial review grace) preserve that still-active
human signal across polls instead of clearing it as a resolved ``NotifyHuman``
episode (PRRT_kwDOSJAM6s6LXscz)."""

_MERGE_BLOCK_ATTENTION_ORIGIN_STATE_KEY = "__awf_merge_block_attention_origin__"
"""Reserved ``MonitorState.threads_addressed_ids`` key carrying structured origin
metadata for ``_MERGE_BLOCK_ATTENTION_STATE_KEY``.

The merge-block marker itself stores the TTL timestamp. This companion key keeps
machine decisions independent from the user-facing ``awaiting_human_reason``
text while staying in the same persisted state map and row transaction."""

_MERGE_BLOCK_ATTENTION_ORIGIN_MERGE_REJECTION = "merge_rejection"


def _non_check_reviewer_settle_started_key(
    *,
    pr_number: int,
    head_sha: str,
    activity_signature: str | None = None,
) -> str:
    """Build state key for a non-check reviewer settle start marker."""
    key = f"{_non_check_reviewer_settle_started_prefix(pr_number=pr_number)}{head_sha}"
    if activity_signature is not None:
        return f"{key}:{activity_signature}"
    return key


def _non_check_reviewer_settle_started_prefix(*, pr_number: int) -> str:
    """Build namespace prefix for non-check reviewer settle state keys."""
    return f"__awf_non_check_reviewer_settle_started__:{pr_number}:"


def _non_check_reviewer_settle_done_key(
    *,
    pr_number: int,
    head_sha: str,
    activity_signature: str | None = None,
) -> str:
    """Build state key for a completed non-check reviewer settle window."""
    key = f"__awf_non_check_reviewer_settle_done__:{pr_number}:{head_sha}"
    if activity_signature is not None:
        return f"{key}:{activity_signature}"
    return key


def _non_check_reviewer_settle_freeze_key(*, pr_number: int, head_sha: str) -> str:
    """Build state key for a remonitor-armed head settle freeze."""
    return f"__awf_non_check_reviewer_settle_freeze__:{pr_number}:{head_sha}"


def _initial_review_grace_started_key(pr_number: int) -> str:
    return f"__awf_initial_review_grace_started__:{pr_number}"


def _initial_review_grace_done_key(pr_number: int) -> str:
    return f"__awf_initial_review_grace_done__:{pr_number}"


def _merge_method_blocked_key(*, pr_number: int, head_sha: str) -> str:
    """Build state key for a PR-head merge-method blocker."""
    return f"__awf_merge_method_blocked__:{pr_number}:{head_sha}"


def _outdated_resolve_requeued_key(thread_id: str) -> str:
    """Build state key flagging an addressed-OUTDATED thread whose resolve was
    requeued after a TRANSIENT forge fault on this poll.

    The transient resolve path keeps the fix verdict (``fix_committed`` /
    ``false_positive``) intact so the next poll retries — but those verdicts do
    NOT block merge, and ``_resolve_addressed_outdated_threads`` runs immediately
    before ``decide`` in the same iteration. Without this flag ``decide`` could
    return ``Merge`` on that very poll, merging over the addressed-but-unresolved
    outdated thread before the promised retry runs. The flag makes ``decide`` hold
    that thread at ``NotifyHuman`` until the resolve succeeds (flag cleared) or a
    permanent fault escalates the verdict to ``needs_human``."""
    return f"__awf_outdated_resolve_requeued__:{thread_id}"


def _operator_decision_key(thread_id: str) -> str:
    """Build state key holding the operator directive that un-parked ``thread_id``.

    When a guide directive retires a thread's ``needs_human`` (issue #938), the
    verdict is cleared so the thread re-enters ``AddressComments``. Without the
    operator's ruling in the follow-up comment-repair prompt the agent sees the
    same reviewer text it already escalated on and can repeat the rejected fix
    and re-park (issue #939). The directive is stashed here so
    ``address_thread_prompt`` can quote it, and dropped again as soon as the
    thread records a verdict other than ``agent_failed`` — that verdict is the
    answer the decision was asking for, and replaying it on later, unrelated
    feedback on the same thread would be stale guidance.
    """
    return f"__operator_decision__:{thread_id}"


# Reserved ``MonitorState.threads_addressed_ids`` key holding the JSON list of
# recently applied operator directives (#1256). CI-failure repair prompts quote
# these so a later ``ReportCiFailure`` cannot undo a guide that already landed.
# Like the other ``__awf_…`` reserved keys it is inert to ``decide()`` itself —
# only the CI-repair prompt loader and the conflict-park helper read it.
_APPLIED_OPERATOR_DIRECTIVES_STATE_KEY = "__awf_applied_operator_directives__"


def _applied_operator_directives_state_key() -> str:
    """Build the reserved key for persisted applied-operator-directive records."""
    return _APPLIED_OPERATOR_DIRECTIVES_STATE_KEY


# Reserved key prefix for a parked CI-repair vs operator-decision conflict on one
# PR head / failing-check signature (#1256). Value is the agent's NEEDS_HUMAN
# reason sentence used for NotifyHuman while the park is live. Digest includes
# run_id plus check name/conclusion so Bitbucket steps that share a pipeline
# UUID still park independently; retry-budget keys remain run-level separately.
_CI_REPAIR_OPERATOR_DECISION_CONFLICT_KEY_PREFIX = "__awf_ci_repair_operator_decision_conflict:"


def _ci_repair_operator_decision_conflict_key_prefix() -> str:
    """Return the reserved prefix for CI-repair operator-decision conflict keys."""
    return _CI_REPAIR_OPERATOR_DECISION_CONFLICT_KEY_PREFIX


# Single workspace-level key for a parked CI-repair conflict undo that failed
# (local reset/clean or hosted remote rewind). Value is the leftover-message
# string. Nothing clears it; exit is cancel + re-adopt. Not seeded on re-adoption.
_CI_REPAIR_CONFLICT_ROLLBACK_PENDING_KEY = "__awf_ci_repair_conflict_rollback_pending"


def _ci_repair_conflict_rollback_pending_key() -> str:
    """Return the reserved workspace-level CI-repair conflict rollback-pending key."""
    return _CI_REPAIR_CONFLICT_ROLLBACK_PENDING_KEY


def _operator_decision_issued_at_key(thread_id: str) -> str:
    """Build state key stamping when an *unbindable* operator ruling was issued.

    A stashed ruling only speaks to the conversation the operator read, so
    ``_operator_decision_for_thread`` retires it once the thread's recorded
    ``__review_thread_body_hash__`` snapshot stops matching the live thread. The
    guide retirement path also clears ``needs_human`` rows that carry NO snapshot
    (the ones outdated-thread hygiene seeds, PRRT_kwDOSJAM6s6fw5zx), and those
    rulings have nothing to compare against: a reviewer reply landing between the
    guide and the re-addressed pass would be replayed under an "operator already
    ruled, do not escalate" heading. The retirement stamps such a ruling with its
    issue time here instead, so reviewer activity newer than the ruling still
    retires it (PRRT_kwDOSJAM6s6fxBwT). Written only when the snapshot is absent;
    a thread that has one is bound by the hash and needs no stamp.
    """
    return f"__operator_decision_at__:{thread_id}"


def _retired_operator_decision_key(thread_id: str) -> str:
    """Build state key parking the operator ruling a recorded verdict answered.

    Retirement of an ``__operator_decision__`` marker is only as durable as the
    verdict that answered it. A fix-cycle rollback — push failure, mid-batch
    abort, resolve retry — clears that unconfirmed verdict and the thread
    re-enters ``AddressComments``, so a deleted ruling would leave the agent
    re-reading only the reviewer text it already escalated on, free to repeat
    the rejected approach and re-park (issue #939). The answered ruling is
    parked here instead of dropped, and ``_clear_addressed_state_by_id``
    restores it alongside the verdict it rolls back. A clear that means
    "superseded by fresh reviewer feedback" drops it for good, because the new
    feedback is not what the operator ruled on.
    """
    return f"__operator_decision_retired__:{thread_id}"


def _initial_review_grace_wall_started_value(started_wall_seconds: float) -> str:
    return f"{started_wall_seconds:.6f}"


def _initial_review_grace_wall_started_value_from_datetime(started_at: datetime) -> str:
    started_dt = started_at
    if started_dt.tzinfo is None:
        started_dt = started_dt.replace(tzinfo=UTC)
    return _initial_review_grace_wall_started_value(started_dt.timestamp())


def _needs_human_reason_key(item_id: str) -> str:
    """Build state key holding a review item's ``needs_human`` / ``defer`` reason."""
    return f"__needs_human_reason__:{item_id}"


def _mutation_park_key(thread_id: str) -> str:
    """Build state key recording an ``AGENT_NON_FIXED_WITH_MUTATION`` park (#1213).

    The value is JSON ``{"rollback_head": <sha or "">, "outdated": <bool>}``: the
    commit the refused attempt was rolled back to, and whether the thread was
    already outdated when it parked. The verdict was rendered on that commit, so
    ``decide()`` re-evaluates the park once the PR head differs from it or the
    thread has since become outdated. Any later verdict for the item drops it.
    """
    return f"__awf_mutation_park__:{thread_id}"


def _item_disposition_key(item_id: str) -> str:
    """Build state key holding a review item's disposition record (#1018).

    The JSON sidecar records the disposition class, the agent's reason, the fix
    commit(s), the tracking-issue URL and — once posted — the id of AWF's
    in-thread disposition reply. A resolve is only ever issued after that reply,
    so the record is both the reply's input and its audit evidence.
    """
    return f"__awf_item_disposition__:{item_id}"


def _disposition_unverified_key(thread_id: str) -> str:
    """Build state key flagging a thread the READY_TO_MERGE audit could not verify.

    Set when a thread resolved by AWF's own identity carries no AWF disposition
    marker (#1018). The operator clears it by reopening the thread: the poll that
    lists it open clears its verdict for re-triage and sets the flag to
    ``reopened``, which keeps branch evidence from re-seeding that verdict. The
    flag is dropped once the thread carries a marker the gate certifies.
    """
    return f"__awf_disposition_unverified__:{thread_id}"


def _disposition_auto_reopen_key(thread_id: str) -> str:
    """Build state key counting AWF's automatic reopens of an unverified thread (#1138).

    The value is the decimal count of reopens that landed. AWF reopens a thread
    the disposition gate flagged at most twice over the PR's life, so the next
    poll re-triages it; past that the gate's blocker asks the operator instead.
    """
    return f"__awf_disposition_auto_reopened__:{thread_id}"


def _disposition_ack_key(thread_id: str, comment_identity: str) -> str:
    """Build state key recording the agent's judgment of a bot reply after AWF's marker.

    Keyed by the thread and the reply's identity (#1138): its id, author and
    body hash, so an edit is a new identity. The value is ``ACKNOWLEDGES``,
    ``NEW_POINT`` or ``UNJUDGED`` (the check failed); every judgment is kept, so
    the check runs at most once per identity, across re-adoption too.
    """
    return f"__awf_disposition_ack__:{thread_id}:{comment_identity}"


def _disposition_ack_pending_key(thread_id: str) -> str:
    """Build state key asking the next poll to judge a thread's bot replies (#1138).

    The disposition gate sets it; the runner step that runs the agent outside the
    merge lock clears it. The value is the decimal count of failed re-reads of the
    thread so far. It is per-workspace bookkeeping and never crosses re-adoption.
    """
    return f"__awf_disposition_ack_pending__:{thread_id}"


def _disposition_readopt_pending_key(thread_id: str) -> str:
    """Build state key marking a ``fixed`` disposition that crossed a moved head live (#1138).

    The value is the adopted head SHA. Until the runner step confirms every
    commit the disposition cites is an ancestor of that head, the gate certifies
    nothing on it; a failed check retires it as a moved-head adoption always did.
    """
    return f"__awf_disposition_readopt_pending__:{thread_id}"


def _disposition_retired_key(thread_id: str, conversation_digest: str) -> str:
    """Build state key recording an AWF disposition reply that was retired (#1018).

    Keyed by the conversation that reply followed: while the thread's newest
    marker still follows exactly that conversation, it is the retired reply,
    which certifies nothing even once the thread has no disposition record left.
    The empty digest records a retired reply whose conversation AWF never read:
    then no marker in the thread certifies without a record (PRRT_kwDOSJAM6s6vc8NC).
    """
    return f"__awf_disposition_retired__:{thread_id}:{conversation_digest}"


def _preserved_attempt_retired_key(thread_id: str) -> str:
    """Build state key recording an operator-retired preserved correction attempt (#1189).

    The value is the full preserved tip the operator's disposition rejected. It
    keeps the retirement's provenance after the ``needs_human`` reason that named
    the tip is gone, so a repeated guide, or a re-adopted successor's ``--hint``,
    is recognized as already applied instead of being reported as unapplicable.
    """
    return f"__awf_preserved_attempt_retired__:{thread_id}"


# Reserved ``MonitorState.threads_addressed_ids`` key holding the summary of the
# current review-thread audit outage (#1018). The disposition gate records its
# ``REVIEW_THREAD_AUDIT_UNAVAILABLE`` audit event once per outage, not once per
# poll, and clears the key on the next successful audit.
_REVIEW_THREAD_AUDIT_UNAVAILABLE_STATE_KEY = "__awf_review_thread_audit_unavailable__"

# Reserved ``MonitorState.threads_addressed_ids`` key holding the JSON list of
# review threads the workspace's FIRST disposition-gate run found resolved by
# AWF's identity without a marker (#1018 rollout). Those predate reply-before-
# resolve: they are counted as a legacy baseline and do not block while their
# conversation stands (see the conversations key below). Its presence also marks
# the first run as done, so every later unmarked resolution blocks.
# A PR AWF opens itself has no such history: its handoff seeds the key empty.
_REVIEW_THREAD_DISPOSITION_BASELINE_STATE_KEY = "__awf_review_thread_disposition_baseline__"

# Reserved ``MonitorState.threads_addressed_ids`` key holding the JSON object
# that ties each legacy-baseline thread to its conversation digest at baseline
# time (#1018). The exemption holds only while that thread stays resolved with
# that same conversation: a reopen or any changed comment retires it for good,
# so new feedback on a grandfathered thread needs a marker like any other.
_REVIEW_THREAD_DISPOSITION_BASELINE_CONVERSATIONS_STATE_KEY = (
    "__awf_review_thread_disposition_baseline_conversations__"
)


def _with_settled_disposition_baseline(
    threads_addressed: Mapping[str, str] | None,
) -> dict[str, str]:
    """Persisted monitor state for a PR AWF just opened, its baseline settled empty.

    Only a PR that predates reply-before-resolve can hold unmarked AWF
    resolutions worth grandfathering. A PR opened now has none, so its first
    disposition-gate run must not take a legacy baseline: every unmarked AWF
    resolution blocks from the first audit on. An existing record is kept.
    """
    return {_REVIEW_THREAD_DISPOSITION_BASELINE_STATE_KEY: "[]", **(threads_addressed or {})}


_REVIEWER_REREVIEW_KEY_PREFIX = "__awf_reviewer_rereview__:"


def _reviewer_rereview_key(*, pr_number: int, head_sha: str, reviewer: str) -> str:
    """Durable reservation for one request by reviewer, pull request, and head."""
    return f"{_REVIEWER_REREVIEW_KEY_PREFIX}{pr_number}:{head_sha}:{reviewer}"
