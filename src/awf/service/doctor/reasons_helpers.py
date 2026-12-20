"""Helper entries for doctor reasons catalog."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from awf.service.doctor.models import DiagnosticStatus

if TYPE_CHECKING:
    from awf.service.doctor.reasons import _ReasonText


def reason_catalog_link(reason_code: str) -> str:
    """Return the local reason catalog anchor for a stable reason code."""
    return f"docs/REASON_CATALOG.md#{reason_code.lower()}"


def get_claude_overlay_reasons(
    reason_text_cls: type[_ReasonText],
) -> dict[str, _ReasonText]:
    """Return catalog reason text for the Claude auth overlay probe (#874).

    Only the *unexpected* code is cataloged. ``CLAUDE_AUTH_OVERLAY_UNAVAILABLE``
    is deliberately left out: it fires correctly at INFO on every hosted/GKE and
    force-copy host, where the per-workspace copy fallback is the right posture,
    so documenting it as a fault would turn a supported platform choice into a
    standing false alarm.
    """
    return {
        "CLAUDE_AUTH_OVERLAY_UNEXPECTEDLY_UNAVAILABLE": reason_text_cls(
            (
                "The per-workspace ``~/.claude`` overlay could not be mounted on a host "
                "that should support it, so provisioning fell back to a full "
                "per-workspace copy (correct, but ~1.7 GB per workspace)."
            ),
            (
                "Inspect ``<work_dir>/auth/_shared/overlay-probe.json``. If the worker "
                "is AppArmor- or seccomp-confined, allow ``mount(2)`` for it (the "
                "compose worker service sets ``security_opt: apparmor:unconfined``); "
                "otherwise leave the copy fallback in place."
            ),
            (
                "A Linux security module denied ``mount(2)`` even though the kernel "
                "advertises overlayfs and the worker holds ``CAP_SYS_ADMIN``. Docker's "
                "``docker-default`` AppArmor profile carries a plain, non-auditing "
                "``deny mount,`` rule, so the refusal appears only as ``EACCES`` "
                "(util-linux reports ``cannot mount overlay read-only``, exit 32) with "
                "no ``dmesg`` or audit record."
            ),
            "awf service status --format json",
            reason_catalog_link("CLAUDE_AUTH_OVERLAY_UNEXPECTEDLY_UNAVAILABLE"),
        ),
    }


def get_salvage_and_monitor_reasons(
    reason_text_cls: type[_ReasonText],
) -> dict[str, _ReasonText]:
    """Return extra catalog reason text entries."""
    return {
        "REVIEWER_REREVIEW_REQUESTED": reason_text_cls(
            "AWF attempted a re-review comment for the reviewer on this PR head.",
            "Wait for the reviewer check to complete again or for its deadline to pass.",
            "The reviewer check failed before AWF resolved one of its review threads.",
            "awf workspace events <workspace_id>",
            reason_catalog_link("REVIEWER_REREVIEW_REQUESTED"),
        ),
        "REVIEWER_REREVIEW_WAIT_EXPIRED": reason_text_cls(
            "The reviewer check did not complete again within the configured wait.",
            "Inspect the reviewer check. AWF resumed its standard CI handling.",
            "The deadline under monitor.reviewer_rereview_wait_seconds passed.",
            "awf workspace events <workspace_id>",
            reason_catalog_link("REVIEWER_REREVIEW_WAIT_EXPIRED"),
        ),
        "REVIEWER_REREVIEW_SEND_FAILED": reason_text_cls(
            "The forge rejected the re-review comment. AWF resumed standard CI handling.",
            "Check whether the monitor identity can comment on the pull request.",
            "The forge returned a definitive error when AWF posted the configured request.",
            "awf workspace events <workspace_id>",
            reason_catalog_link("REVIEWER_REREVIEW_SEND_FAILED"),
        ),
        "MONITOR_ACTION_MOOT_PR_TERMINAL": reason_text_cls(
            "The PR merged or closed while the monitor action was still running.",
            (
                "No action required. AWF discarded the now-pointless push, pause, and "
                "notification and completed (merged) or aborted (closed) the workspace. "
                "The unpushed local commit sha is on the "
                "``workspace.monitor_action_moot`` event if you need to recover the work."
            ),
            (
                "A long agent action (comment repair, CI fix, base sync, or operator-hint "
                "resume) outlived its pull request, so its result could no longer be "
                "published."
            ),
            "awf workspace events <workspace_id>",
            reason_catalog_link("MONITOR_ACTION_MOOT_PR_TERMINAL"),
        ),
        "MONITOR_ACTION_MOOT_RECHECK_FAILED": reason_text_cls(
            "AWF could not re-read PR state after a monitor action finished.",
            (
                "No immediate action required — AWF fell back to the original action "
                "path (push, pause, or notification). If this recurs, check forge API "
                "health and the workspace repo_url."
            ),
            (
                "The post-action pull-request re-fetch hit a transient forge fault, or the "
                "workspace ``repo_url`` could not be parsed into a repository reference."
            ),
            "awf workspace logs <workspace_id>",
            reason_catalog_link("MONITOR_ACTION_MOOT_RECHECK_FAILED"),
        ),
        "PR_HEAD_NOT_SYNCHRONIZED": reason_text_cls(
            (
                "GitHub accepted AWF's push to the PR head branch but has not "
                "synchronized the pull request, so the PR still reports an older head."
            ),
            (
                "Compare the branch tip and PR head on the "
                "``monitor.pr_head_not_synchronized`` event. GitHub usually "
                "re-synchronizes on a new push, or on closing and reopening the PR. "
                "AWF does neither automatically; it keeps monitoring and resumes once "
                "the PR reports the pushed head."
            ),
            (
                "A forge-side synchronization stall after an accepted push (often a "
                "sync-base merge commit): ``git ls-remote`` shows the pushed commit "
                "while the PR's ``headRefOid`` and merge state stay on the old head."
            ),
            "awf workspace events <workspace_id>",
            reason_catalog_link("PR_HEAD_NOT_SYNCHRONIZED"),
        ),
        "POST_AGENT_FORMAT_REPAIR_FAILED": reason_text_cls(
            (
                "AWF detected a repairable post-agent pre-commit failure but the "
                "repair pipeline itself exited non-zero before the retry commit could run."
            ),
            "Inspect the workspace logs for the repair sub-step stderr, fix the toolchain or git state, and remonitor.",
            (
                "The workspace image is missing `uv` or dev extras, the pinned Python "
                "version is unavailable, `ruff` crashed on flagged paths, or the "
                "post-repair `git add` failed. The corresponding "
                "``workspace.post_agent_commit_repair`` event records "
                '``retry_outcome="error"``.'
            ),
            "awf workspace logs <workspace_id>",
            reason_catalog_link("POST_AGENT_FORMAT_REPAIR_FAILED"),
        ),
        "POST_AGENT_GIT_ADD_FAILED": reason_text_cls(
            (
                "``git add -A`` failed during post-agent salvage (e.g. exit 128 with "
                "``fatal: not a git repository``)."
            ),
            "Inspect the worktree, recover any salvageable files manually, and recreate the workspace.",
            (
                "The agent damaged the worktree's git metadata or removed ``.git``; "
                "no commit could be attempted to capture work."
            ),
            "awf workspace logs <workspace_id>",
            reason_catalog_link("POST_AGENT_GIT_ADD_FAILED"),
        ),
        "PROVIDER_AUTH_FAILED": reason_text_cls(
            (
                "A workspace agent or PR monitor could not run because the selected "
                "LLM provider authentication failed."
            ),
            (
                "Refresh the provider credentials, restart or rebuild the AWF "
                "service/runtime if credentials are mounted into containers, then "
                "remonitor or reschedule the workspace."
            ),
            (
                "The provider token is expired, reused, missing inside the workspace "
                "runtime, or rejected by the provider CLI/API."
            ),
            "awf service doctor",
            reason_catalog_link("PROVIDER_AUTH_FAILED"),
        ),
        "OLLAMA_MODEL_PULL_FAILED": reason_text_cls(
            (
                "AWF could not make the requested OpenCode/Ollama model available: the "
                "host daemon failed to pull it before the agent run."
            ),
            (
                "Check the host Ollama daemon (`ollama ls`, `ollama pull <model>`), "
                "confirm the model name and registry reachability, then recreate or "
                "remonitor the workspace once the model can be pulled."
            ),
            (
                "The requested model is not present in the daemon's `/api/tags`, is not "
                "an Ollama Cloud (`:cloud`) model, and the streamed `POST /api/pull` "
                "reported an error, timed out, or left the model still missing — for "
                "example a misspelled model name or an unreachable model registry."
            ),
            "awf workspace logs <workspace_id>",
            reason_catalog_link("OLLAMA_MODEL_PULL_FAILED"),
        ),
        "MONITOR_RECOVERY_SUPERSEDED": reason_text_cls(
            (
                "AWF cancelled a PR-monitor recovery operation because another worker "
                "claimed the monitor lease and started a replacement recovery operation."
            ),
            (
                "No action is usually required if another recovery operation is already "
                "running. If the workspace is stuck without an active monitor, remonitor it."
            ),
            (
                "This worker lost the monitoring_pr claim to another worker that registered "
                "a replacement remonitor recovery operation before this worker could finalize."
            ),
            "awf workspace show <workspace_id>",
            reason_catalog_link("MONITOR_RECOVERY_SUPERSEDED"),
        ),
        "MONITOR_RECOVERY_CHECKOUT_RESTORE_FAILED": reason_text_cls(
            (
                "Hosted PR-monitor resume could not restore the managed worktree checkout "
                "after a worker pod replacement (missing adoption tip, repo, or git failure)."
            ),
            (
                "Confirm the workspace still has durable PR/adoption metadata and that "
                "GitHub auth can fetch refs/pull/<n>/head (or the forge-neutral head "
                "branch), then remonitor. Do not expect Compose metadata on hosted rows."
            ),
            (
                "The replacement control-worker pod has no pod-local worktree under "
                "<work_dir>/git/worktrees, and checkout reconstruction failed closed."
            ),
            "awf workspace remonitor <workspace_id>",
            reason_catalog_link("MONITOR_RECOVERY_CHECKOUT_RESTORE_FAILED"),
        ),
        "CI_REPAIR_OPERATOR_DECISION_CONFLICT": reason_text_cls(
            (
                "A CI-failure repair found that fixing a failing check would undo an "
                "operator decision already applied on this PR, so AWF pushed nothing "
                "and parked for a human."
            ),
            (
                "Read the agent's NEEDS_HUMAN sentence on the awaiting-human attention. "
                "Either guide the monitor with a new directive (which clears the park), "
                "include a line that is exactly ``AWF-FORGET-DECISIONS`` to withdraw "
                "stored applied decisions, change the failing checks or PR head, or "
                "resolve the conflict manually and remonitor."
            ),
            (
                "The CI repair prompt included applied operator directives (#1256); the "
                "agent ended with ``AWF-VERDICT: NEEDS_HUMAN`` because a failing check "
                "could only pass by contradicting one of those decisions."
            ),
            "awf workspace guide <workspace_id> --directive '<clarifying directive>'",
            reason_catalog_link("CI_REPAIR_OPERATOR_DECISION_CONFLICT"),
        ),
        "CI_REPAIR_CONFLICT_ROLLBACK_PENDING": reason_text_cls(
            (
                "A CI-failure repair reported an operator-decision conflict, but AWF "
                "could not finish undoing the repair residue (worktree reset/clean or "
                "hosted remote rewind), so the workspace stayed in monitoring_pr and "
                "parked for a human."
            ),
            (
                "Inspect the awaiting-human message for what is left (leftover worktree "
                "edits, or a remote head not rewound to the pre-repair SHA). Cancel and "
                "re-adopt for a clean worktree — nothing clears this park (not a new "
                "guide, AWF-FORGET-DECISIONS, or re-adoption seed). Do not expect AWF "
                "to dispatch another agent while this park is set."
            ),
            (
                "The conflict undo failed closed into "
                "``CI_REPAIR_CONFLICT_ROLLBACK_PENDING`` instead of failing the "
                "workspace; the park holds the leftover message until cancel + re-adopt."
            ),
            "awf workspace cancel <workspace_id>",
            reason_catalog_link("CI_REPAIR_CONFLICT_ROLLBACK_PENDING"),
        ),
    }


def resolve_reason_text(
    text: _ReasonText | None,
    reason_text_cls: type[_ReasonText],
    reason: str,
    *,
    label: str,
    status: DiagnosticStatus,
    context: Mapping[str, str] | None = None,
) -> _ReasonText:
    """Return catalog text or fallback diagnostic guidance for a reason."""
    if text is None:
        msg = (
            f"{label} check passed."
            if status == "ok"
            else (
                f"{label} check was skipped."
                if status == "skipped"
                else f"{label} check reported {status}."
            )
        )
        act = (
            "No action required."
            if status == "ok"
            else (
                "Fix prerequisite checks first."
                if status == "skipped"
                else "Inspect diagnostic detail and matching check."
            )
        )
        cause = (
            ""
            if status == "ok"
            else ("Prerequisites failed." if status == "skipped" else "An unknown check failed.")
        )
        cmd = "" if status == "ok" else "awf service doctor"
        return reason_text_cls(msg, act, cause, cmd, "")
    if context and reason in ("API_UNREACHABLE", "PORT_OPEN"):
        val = context.get("url" if reason == "API_UNREACHABLE" else "endpoint")
        if val:
            summary = (
                f"AWF API is not reachable at {val}."
                if reason == "API_UNREACHABLE"
                else f"{val} is accepting connections."
            )
            return reason_text_cls(
                summary, text.action, text.likely_cause, text.related_command, text.docs_link
            )
    return text
