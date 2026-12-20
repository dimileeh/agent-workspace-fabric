"""A resolved review can leave a stale reviewer failure on the unchanged head."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from awf.common.commands import FakeCommandRunner
from awf.common.github_client import GitHubClient, RepoRef
from awf.db.enums import OperationType
from awf.db.repositories import OperationRepository, WorkspaceRepository
from awf.db.session import make_session_factory
from awf.runtime.pr_monitor import (
    AddressComments,
    Merge,
    MonitorState,
    NotifyHuman,
    ReportCiFailure,
    WaitForCI,
)
from awf.runtime.pr_monitor_runner.applied_operator_directives import (
    mark_ci_repair_operator_decision_conflict,
)
from awf.runtime.pr_monitor_runner.reviewer_rereview_io import observe_reviewer_rereview
from awf.runtime.pr_monitor_runner.thread_disposition import (
    ThreadDisposition,
    record_item_disposition,
)
from awf.runtime.pr_monitor_runner.thread_disposition_reply import record_resolve_landed
from tests.postgres import postgres_test_engine
from tests.unit.runtime._monitor_runner_fixtures import (
    FakeAdapter,
    RecordedSleep,
    make_runner,
    pr_payload,
    seed_monitoring_workspace,
    stop_monitor_after_polls,
    thread_node,
)

pytestmark = pytest.mark.unit
_HEAD = "a" * 40
_NEXT_HEAD = "b" * 40
_NOW = datetime(2026, 5, 6, 10, 5, tzinfo=UTC)
_CHECK_COMPLETED = _NOW - timedelta(minutes=1)
_THREAD_ID = "review-thread"
_BODY = "@greptileai review"


def _check(
    *,
    app: str = "greptile-apps",
    name: str = "Greptile",
    run_id: str = "review-check",
    conclusion: str | None = "FAILURE",
    completed_at: datetime | None = _CHECK_COMPLETED,
) -> dict:
    return {
        "__typename": "CheckRun",
        "id": run_id,
        "name": name,
        "status": "COMPLETED" if conclusion else "QUEUED",
        "conclusion": conclusion,
        "completedAt": completed_at.isoformat() if completed_at is not None else None,
        "checkSuite": {"app": {"slug": app}},
    }


def _payload(
    *,
    head: str = _HEAD,
    check_head: str | None = None,
    reviewer: str = "greptile-apps",
    contexts: list[dict] | None = None,
    check_state: str = "FAILURE",
    threads: tuple[dict, ...] = (),
    ref_event: datetime | None = None,
    ref_events_known: bool = True,
    truncated: bool = False,
) -> str:
    resolved = thread_node(tid=_THREAD_ID, author=f"{reviewer}[bot]")
    resolved["isResolved"] = True
    payload = json.loads(
        pr_payload(
            head_sha=head,
            check_state=check_state,
            check_contexts=[_check()] if contexts is None else contexts,
            threads=[resolved, *threads],
        )
    )
    pr = payload["data"]["repository"]["pullRequest"]
    commit = pr["commits"]["nodes"][0]["commit"]
    commit["oid"] = check_head or head
    if truncated:
        commit["statusCheckRollup"]["contexts"]["pageInfo"] = {"hasNextPage": True}
    if ref_events_known:
        pr["headRefEvents"] = {"nodes": [{"createdAt": ref_event.isoformat()}] if ref_event else []}
    return json.dumps(payload)


class _Scenario:
    def __init__(self, factory: async_sessionmaker[AsyncSession], workspace_id: str, path: Path):
        self.factory = factory
        self.workspace_id = workspace_id
        self.path = path
        self.now = _NOW
        self.cmd = FakeCommandRunner()
        self.cmd.respond_when(lambda args: "rev-list" in args, stdout="0\n")
        self.cmd.respond_when(lambda args: args[0] == "git")
        self.cmd.respond_when(
            lambda args: args[:3] == ["gh", "run", "view"],
            stdout="AssertionError: expected 200, got 500",
        )
        self.sleep = RecordedSleep()
        self.adapter = FakeAdapter()
        self.runner = self.restart()
        self.actions: list = []

    def restart(self, **config: Any):
        self.runner = make_runner(
            factory=self.factory,
            cmd=self.cmd,
            adapter=self.adapter,
            sleep_fn=self.sleep,
            worktrees_root=self.path,
            gh=GitHubClient(self.cmd),
            now=lambda: self.now,
        )
        self.runner._config = replace(self.runner._config, **config)
        return self.runner

    async def resolve(self, *, at: datetime | None = _NOW, disposition: bool = True) -> None:
        record = ThreadDisposition(
            item_id=_THREAD_ID,
            disposition_class="false_positive",
            verdict="false_positive",
            source="operator_disposition",
            reason="Reviewed and dismissed.",
            reply_comment_id="disposition-reply",
        )
        if not disposition:
            return
        if at is None:
            state = MonitorState()
            record_item_disposition(state, replace(record, resolved=True))
            await self.runner._persist_state(self.workspace_id, state)
            return
        with patch.object(self.runner._deps, "now", return_value=at):
            await record_resolve_landed(
                self.runner,
                workspace_id=self.workspace_id,
                state=MonitorState(),
                disposition=record,
            )

    async def poll(
        self,
        *payloads: str,
        runs: str = "[]",
        simulate_ci_conflict: bool = False,
        cancel_during_action: bool = False,
    ) -> None:
        self.cmd.respond_when(lambda args: args[:3] == ["gh", "pr", "comment"])
        for payload in payloads:
            self.cmd.queue_result(stdout=payload)
            self.cmd.queue_result(stdout=runs)
        execute = self.runner._execute

        async def capture_action(**kwargs: Any) -> bool:
            action = kwargs["action"]
            self.actions.append(action)
            if isinstance(action, WaitForCI):
                return await execute(**kwargs)
            if simulate_ci_conflict and isinstance(action, ReportCiFailure):
                mark_ci_repair_operator_decision_conflict(
                    kwargs["state"],
                    head_sha=kwargs["status"].head_sha,
                    failures=action.failures,
                    reason="Reviewer check conflicts with operator decision",
                )
            return False

        stop = (
            nullcontext()
            if cancel_during_action
            else stop_monitor_after_polls(self.runner, len(payloads))
        )
        with patch.object(self.runner, "_execute", side_effect=capture_action), stop:
            await self.runner.run(
                workspace_id=self.workspace_id,
                compose_project="test",
                compose_file=self.path / "compose.yml",
            )

    @property
    def posts(self) -> list[str]:
        return [
            call.args[-1] for call in self.cmd.calls if call.args[:3] == ["gh", "pr", "comment"]
        ]

    async def events(self) -> list:
        workspace = await self.runner._load_workspace(self.workspace_id)
        return [
            event
            for event in workspace.events
            if (event.reason_code or "").startswith("REVIEWER_REREVIEW_")
        ]


@pytest.fixture
async def scenario(tmp_path: Path) -> AsyncIterator[_Scenario]:
    async with postgres_test_engine() as engine:
        factory = make_session_factory(engine)
        yield _Scenario(factory, await seed_monitoring_workspace(factory, head_sha=_HEAD), tmp_path)


async def test_requests_one_rereview_after_operator_disposition_without_a_push(
    scenario: _Scenario,
) -> None:
    await scenario.resolve()
    with structlog.testing.capture_logs() as captured:
        await scenario.poll(_payload(), _payload())
    assert scenario.posts == [_BODY]
    deadline = _NOW + timedelta(seconds=900)
    assert scenario.actions == [WaitForCI(reason="reviewer_rereview", wait_until=deadline)] * 2
    assert scenario.sleep.calls == [60, 60]
    assert not scenario.adapter.calls

    scenario.now += timedelta(seconds=890)
    scenario.restart()
    await scenario.poll(_payload())
    assert scenario.posts == [_BODY]
    assert scenario.actions[-1].wait_until == deadline
    assert scenario.sleep.calls[-1] == 10
    async with scenario.factory() as session:
        operations = await OperationRepository(session).list_all(workspace_id=scenario.workspace_id)
    assert all(operation.type != OperationType.ci_repair.value for operation in operations)
    assert any(
        (operation.payload or {}).get("wait_reason") == "reviewer_rereview"
        for operation in operations
    )
    [event] = await scenario.events()
    assert event.reason_code == "REVIEWER_REREVIEW_REQUESTED"
    assert event.payload["checks"][0]["run_id"] == "review-check"
    assert _BODY not in str(event.payload)
    [log] = [entry for entry in captured if entry.get("reason_code") == event.reason_code]
    assert log["reviewer"] == "greptile-apps"
    assert _BODY not in str(log)


async def test_creator_owned_review_check_with_actions_url_waits_until_expiry(
    scenario: _Scenario,
) -> None:
    await scenario.resolve()
    reviewer = "example-reviewer"
    body = "@example-reviewer review"
    scenario.restart(reviewer_rereview_comments={reviewer: body})
    check = _check(name="Quality review")
    check["checkSuite"] = {"creator": {"login": reviewer}}
    check["detailsUrl"] = "https://github.com/example/widgets/actions/runs/123/job/456"
    payload = _payload(reviewer=reviewer, contexts=[check])

    await scenario.poll(payload, runs="[]")
    scenario.now += timedelta(seconds=890)
    await scenario.poll(payload, runs="[]")

    assert scenario.posts == [body]
    deadline = _NOW + timedelta(seconds=900)
    assert scenario.actions == [WaitForCI(reason="reviewer_rereview", wait_until=deadline)] * 2
    assert scenario.sleep.calls == [60, 10]

    scenario.now = deadline
    await scenario.poll(payload, runs="[]")

    action = scenario.actions[-1]
    assert isinstance(action, ReportCiFailure)
    assert [(failure.run_id, failure.check_run_id) for failure in action.failures] == [
        ("123", "review-check")
    ]
    assert scenario.posts == [body]


@pytest.mark.parametrize("unverified_rollup", ["stale", "truncated"])
async def test_listed_actions_reviewer_check_waits_with_current_complete_rollup(
    scenario: _Scenario, unverified_rollup: str
) -> None:
    await scenario.resolve()
    check = _check(name="Code review")
    check["checkSuite"] = {"creator": {"login": "greptile-apps"}}
    check["detailsUrl"] = "https://github.com/example/widgets/actions/runs/123/job/456"
    run = {
        "name": "Review workflow",
        "status": "completed",
        "conclusion": "failure",
        "databaseId": 123,
    }
    runs = json.dumps([run])
    payload = _payload(contexts=[check])

    await scenario.poll(payload, payload, runs=runs)

    assert scenario.posts == [_BODY]
    deadline = _NOW + timedelta(seconds=900)
    assert scenario.actions == [WaitForCI(reason="reviewer_rereview", wait_until=deadline)] * 2
    assert not scenario.adapter.calls
    async with scenario.factory() as session:
        operations = await OperationRepository(session).list_all(workspace_id=scenario.workspace_id)
    assert all(operation.type != OperationType.ci_repair.value for operation in operations)

    payload = _payload(
        check_head=_NEXT_HEAD if unverified_rollup == "stale" else _HEAD,
        truncated=unverified_rollup == "truncated",
        contexts=[check],
    )
    await scenario.poll(payload, runs=runs)

    action = scenario.actions[-1]
    assert isinstance(action, ReportCiFailure)
    assert [failure.run_id for failure in action.failures] == ["123"]
    assert scenario.posts == [_BODY]


@pytest.mark.parametrize("listed", [False, True])
async def test_unrelated_job_sharing_reviewer_workflow_keeps_ci_priority(
    scenario: _Scenario, listed: bool
) -> None:
    await scenario.resolve()
    reviewer = _check(name="Code review")
    reviewer["checkSuite"] = {"creator": {"login": "greptile-apps"}}
    reviewer["detailsUrl"] = "https://github.com/example/widgets/actions/runs/123/job/456"
    build = _check(name="Build", app="github-actions", run_id="build-check")
    build["detailsUrl"] = "https://github.com/example/widgets/actions/runs/123/job/789"
    payload = _payload(
        contexts=[reviewer, build],
        threads=(thread_node(tid="other-comment", author="another-reviewer"),),
    )
    run = {"name": "Checks", "status": "completed", "conclusion": "failure", "databaseId": 123}

    await scenario.poll(payload, runs=json.dumps([run] if listed else []))

    assert scenario.posts == [_BODY]
    [action] = scenario.actions
    assert isinstance(action, ReportCiFailure)
    [failure] = action.failures
    assert failure.run_id == "123"
    assert (failure.name, failure.check_run_id) == (
        ("Checks", None) if listed else ("Build", "build-check")
    )
    assert "AssertionError: expected 200, got 500" in failure.log_excerpt
    log_calls = [call for call in scenario.cmd.calls if call.args[:3] == ["gh", "run", "view"]]
    assert len(log_calls) == 1


@pytest.mark.parametrize("rollup_gap", ["missing_rollup", "missing_oid", "stale_oid"])
async def test_rereview_wait_survives_a_missing_or_stale_rollup(
    scenario: _Scenario, rollup_gap: str
) -> None:
    await scenario.resolve()
    await scenario.poll(_payload())
    scenario.now += timedelta(seconds=890)
    scenario.restart()

    rerun = _check(run_id="unconfirmed-rerun", completed_at=scenario.now)
    if rollup_gap == "stale_oid":
        rerun["detailsUrl"] = "https://checks.example/review"
    payload = json.loads(_payload(check_head=_NEXT_HEAD, contexts=[rerun]))
    commit = payload["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]
    if rollup_gap == "missing_rollup":
        del commit["statusCheckRollup"]
    if rollup_gap != "stale_oid":
        del commit["oid"]
    await scenario.poll(json.dumps(payload))

    deadline = _NOW + timedelta(seconds=900)
    assert scenario.actions == [WaitForCI(reason="reviewer_rereview", wait_until=deadline)] * 2
    assert scenario.sleep.calls[-1] == 10
    assert scenario.posts == [_BODY]
    assert not scenario.adapter.calls

    scenario.now += timedelta(seconds=10)
    await scenario.poll(_payload())
    assert isinstance(scenario.actions[-1], NotifyHuman)
    assert [event.reason_code for event in await scenario.events()] == [
        "REVIEWER_REREVIEW_REQUESTED",
        "REVIEWER_REREVIEW_WAIT_EXPIRED",
    ]


@pytest.mark.parametrize("rollup_head", ["stale", "unknown"])
@pytest.mark.parametrize("unrelated_failure", ["external_check", "actions_fallback", "status"])
async def test_unverified_unrelated_rollup_failure_keeps_rereview_deadline(
    scenario: _Scenario, rollup_head: str, unrelated_failure: str
) -> None:
    await scenario.resolve()
    await scenario.poll(_payload())
    scenario.now += timedelta(seconds=890)
    scenario.restart()

    if unrelated_failure == "external_check":
        unrelated = _check(app="external-ci", name="Build", run_id="other-check")
        unrelated["detailsUrl"] = "https://checks.example/build"
    elif unrelated_failure == "actions_fallback":
        unrelated = _check(app="github-actions", name="Build", run_id="other-check")
        unrelated["detailsUrl"] = "https://github.com/example/widgets/actions/runs/789/job/456"
    else:
        unrelated = {"__typename": "StatusContext", "context": "Build", "state": "FAILURE"}
    payload = json.loads(_payload(check_head=_NEXT_HEAD, contexts=[_check(), unrelated]))
    if rollup_head == "unknown":
        del payload["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]["oid"]
    await scenario.poll(json.dumps(payload), runs="[]")

    deadline = _NOW + timedelta(seconds=900)
    assert scenario.actions == [WaitForCI(reason="reviewer_rereview", wait_until=deadline)] * 2
    assert scenario.sleep.calls[-1] == 10
    assert scenario.posts == [_BODY]
    assert [event.reason_code for event in await scenario.events()] == [
        "REVIEWER_REREVIEW_REQUESTED"
    ]


@pytest.mark.parametrize("truncated", [False, True])
async def test_ambiguous_replacement_keeps_rereview_deadline(
    scenario: _Scenario, truncated: bool
) -> None:
    await scenario.resolve()
    await scenario.poll(_payload())
    scenario.now += timedelta(seconds=890)
    scenario.restart()

    replacement = _check(
        run_id="other-review-check", conclusion="SUCCESS", completed_at=scenario.now
    )
    contexts = [replacement] if truncated else [_check(), replacement]
    await scenario.poll(
        _payload(
            contexts=contexts,
            check_state="SUCCESS" if truncated else "FAILURE",
            truncated=truncated,
        )
    )

    deadline = _NOW + timedelta(seconds=900)
    assert scenario.actions == [WaitForCI(reason="reviewer_rereview", wait_until=deadline)] * 2
    assert scenario.sleep.calls[-1] == 10
    assert scenario.posts == [_BODY]
    assert [event.reason_code for event in await scenario.events()] == [
        "REVIEWER_REREVIEW_REQUESTED"
    ]


@pytest.mark.parametrize("green", [True, False])
@pytest.mark.parametrize("new_run", [True, False])
async def test_fresh_result_after_an_inflight_rerun(scenario: _Scenario, green, new_run) -> None:
    await scenario.resolve()
    await scenario.poll(_payload())
    scenario.now += timedelta(seconds=60)
    run_id = "another-review-check" if new_run else "review-check"
    await scenario.poll(
        _payload(
            contexts=[_check(run_id=run_id, conclusion=None, completed_at=None)],
            check_state="PENDING",
        ),
        _payload(contexts=[_check(run_id="older-result")]),
        _payload(contexts=[], check_state="SUCCESS"),
    )
    assert all(isinstance(action, WaitForCI) for action in scenario.actions)
    await scenario.poll(
        _payload(
            contexts=[
                _check(
                    run_id=run_id,
                    conclusion="SUCCESS" if green else "FAILURE",
                    completed_at=scenario.now,
                )
            ],
            check_state="SUCCESS" if green else "FAILURE",
        )
    )
    assert isinstance(scenario.actions[-1], Merge if green else NotifyHuman)
    assert scenario.posts == [_BODY]
    # The consumed reservation survives a stale read of the original result.
    await scenario.poll(_payload())
    assert isinstance(scenario.actions[-1], NotifyHuman)


@pytest.mark.parametrize("truncated", [False, True])
async def test_uses_github_timestamp_precision_for_a_fast_rerun(
    scenario: _Scenario, truncated: bool
) -> None:
    await scenario.resolve()
    scenario.now += timedelta(milliseconds=200)
    await scenario.poll(_payload())
    scenario.now += timedelta(milliseconds=300)
    contexts = [_check(conclusion="SUCCESS", completed_at=_NOW)]
    if truncated:
        contexts.append(_check(run_id="other-review-check", conclusion="SUCCESS"))
    await scenario.poll(_payload(contexts=contexts, check_state="SUCCESS", truncated=truncated))
    assert isinstance(scenario.actions[-1], Merge)
    assert scenario.posts == [_BODY]


@pytest.mark.parametrize("ref_event", [_NOW, _NOW - timedelta(seconds=1)])
async def test_return_to_same_sha_invalidates_wait_and_keeps_reservation(
    scenario: _Scenario, ref_event: datetime
) -> None:
    await scenario.resolve()
    scenario.now += timedelta(milliseconds=200)
    older_event = _CHECK_COMPLETED - timedelta(seconds=1)
    await scenario.poll(_payload(ref_event=older_event))
    assert isinstance(scenario.actions[-1], WaitForCI)

    scenario.now += timedelta(milliseconds=300)
    await scenario.poll(_payload(ref_event=ref_event))
    assert isinstance(scenario.actions[-1], NotifyHuman)

    scenario.restart()
    await scenario.poll(_payload(ref_event=older_event))
    assert isinstance(scenario.actions[-1], NotifyHuman)
    assert scenario.posts == [_BODY]
    assert [event.reason_code for event in await scenario.events()] == [
        "REVIEWER_REREVIEW_REQUESTED"
    ]


@pytest.mark.parametrize("pending", [False, True])
async def test_wait_expires_once_and_resumes_normal_ci_policy(scenario: _Scenario, pending) -> None:
    await scenario.resolve()
    scenario.restart(reviewer_rereview_wait_seconds=20)
    await scenario.poll(_payload())
    assert scenario.sleep.calls == [20]
    scenario.now += timedelta(seconds=20)
    expired = (
        _payload(contexts=[_check(conclusion=None, completed_at=None)], check_state="PENDING")
        if pending
        else _payload()
    )
    await scenario.poll(expired, expired)

    assert scenario.posts == [_BODY]
    assert [event.reason_code for event in await scenario.events()] == [
        "REVIEWER_REREVIEW_REQUESTED",
        "REVIEWER_REREVIEW_WAIT_EXPIRED",
    ]
    action = scenario.actions[-1]
    if pending:
        assert action == WaitForCI(reason="pending_checks")
    else:
        assert isinstance(action, NotifyHuman)


@pytest.mark.parametrize(
    "case",
    [
        "open",
        "outdated",
        "unknown_author",
        "non_awf",
        "legacy",
        "early",
        "equal",
        "head_moved",
        "force_push",
        "unknown_history",
        "other_reviewer",
        "ordinary_same_name",
        "ambiguous",
        "duplicate_context",
        "empty_mapping",
        "wait_disabled",
        "old_head",
        "unsynchronized",
        "truncated",
    ],
)
async def test_ineligible_checks_keep_existing_handling(scenario: _Scenario, case: str) -> None:
    await scenario.resolve(
        at={
            "legacy": None,
            "early": _CHECK_COMPLETED - timedelta(seconds=1),
            "equal": _CHECK_COMPLETED,
        }.get(case, _NOW),
        disposition=case != "non_awf",
    )
    if case in {"open", "outdated", "unknown_author"}:
        thread = thread_node(tid="unresolved-thread", author="greptile-apps[bot]")
        thread["isOutdated"] = case == "outdated"
        if case == "unknown_author":
            thread["comments"]["nodes"][0]["author"] = None
        payload = _payload(threads=(thread,))
    elif case == "head_moved":
        payload = _payload(head=_NEXT_HEAD, check_head=_HEAD)
    elif case == "force_push":
        payload = _payload(ref_event=_CHECK_COMPLETED + timedelta(seconds=1))
    elif case == "unknown_history":
        payload = _payload(ref_events_known=False)
    elif case in {"other_reviewer", "ordinary_same_name", "ambiguous"}:
        name = "unrelated" if case == "other_reviewer" else "Greptile"
        if case == "ambiguous":
            scenario.restart(
                reviewer_rereview_comments={"greptile-apps": _BODY, "example": "review"}
            )
        payload = _payload(contexts=[_check(name=name, app="example")])
    elif case == "duplicate_context":
        payload = _payload(contexts=[_check(), _check(run_id="duplicate-review")])
    elif case == "old_head":
        payload = _payload(check_head=_NEXT_HEAD)
    elif case == "truncated":
        payload = _payload(truncated=True)
    else:
        payload = _payload()
    if case == "empty_mapping":
        scenario.restart(reviewer_rereview_comments={})
    if case == "wait_disabled":
        scenario.restart(reviewer_rereview_wait_seconds=0)
    if case == "unsynchronized":
        await scenario.runner._persist_state(
            scenario.workspace_id, MonitorState(last_push_sha=_NEXT_HEAD)
        )

    await scenario.poll(payload)
    assert scenario.posts == []
    assert await scenario.events() == []
    action = scenario.actions[-1]
    if case == "unsynchronized":
        assert action == WaitForCI(reason="pr_head_not_synchronized")
    elif case in {"open", "outdated", "unknown_author"}:
        assert isinstance(action, AddressComments)
    else:
        assert isinstance(action, NotifyHuman)


async def test_new_head_can_request_again_but_returning_to_requested_head_dedupes(
    scenario: _Scenario,
) -> None:
    await scenario.resolve()
    await scenario.poll(_payload())
    scenario.now += timedelta(minutes=1)
    await scenario.resolve(at=scenario.now)
    await scenario.poll(_payload(head=_NEXT_HEAD, contexts=[_check(run_id="review-of-new-head")]))
    await scenario.poll(_payload(ref_event=scenario.now))
    assert scenario.posts == [_BODY, _BODY]
    assert [event.payload["head_sha"] for event in await scenario.events()] == [_HEAD, _NEXT_HEAD]
    assert isinstance(scenario.actions[-1], NotifyHuman)


@pytest.mark.parametrize("stale_rollup", [False, True])
async def test_other_ci_failure_keeps_priority_over_new_feedback(
    scenario: _Scenario, stale_rollup: bool
) -> None:
    await scenario.resolve()
    body = "  @example review\n"
    scenario.restart(reviewer_rereview_comments={"example-reviewer": body})
    ordinary_run = {
        "name": "Quality review",
        "status": "completed",
        "conclusion": "failure",
        "databaseId": 123,
    }
    reviewer_check = _check(name="Quality review", app="example-reviewer")
    actions_check = _check(name="Quality review", app="github-actions", run_id="actions-check")
    actions_check["detailsUrl"] = "https://github.com/example/widgets/actions/runs/123/job/456"
    if stale_rollup:
        await scenario.poll(_payload(reviewer="example-reviewer", contexts=[reviewer_check]))
        assert isinstance(scenario.actions[-1], WaitForCI)
        actions_check["detailsUrl"] = "https://github.com/example/widgets/actions/runs/789/job/456"
    payload = _payload(
        check_head=_NEXT_HEAD if stale_rollup else _HEAD,
        reviewer="example-reviewer",
        contexts=[reviewer_check, actions_check],
        threads=(thread_node(tid="other-comment", author="another-reviewer"),),
    )

    await scenario.poll(payload, runs=json.dumps([ordinary_run]))
    action = scenario.actions[-1]
    assert isinstance(action, ReportCiFailure)
    assert [
        (failure.name, failure.run_id, failure.check_run_id) for failure in action.failures
    ] == [("Quality review", "123", None)]
    assert scenario.posts == [body]


async def test_red_rerun_returns_to_ci_repair_then_operator_decision_conflict(
    scenario: _Scenario,
) -> None:
    await scenario.resolve()
    await scenario.poll(_payload())
    assert isinstance(scenario.actions[-1], WaitForCI)
    scenario.now += timedelta(seconds=20)
    rerun = _check(run_id="completed-rerun", completed_at=scenario.now)
    rerun["detailsUrl"] = "https://checks.example/review"
    finished = _payload(contexts=[rerun])
    await scenario.poll(finished, finished, simulate_ci_conflict=True)

    assert isinstance(scenario.actions[-2], ReportCiFailure)
    assert scenario.actions[-2].failures[0].check_run_id == "completed-rerun"
    assert isinstance(scenario.actions[-1], NotifyHuman)
    assert scenario.actions[-1].reason_code == "CI_REPAIR_OPERATOR_DECISION_CONFLICT"
    assert scenario.posts == [_BODY]


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_send_failure_releases_or_holds_based_on_delivery_evidence(
    scenario: _Scenario,
    ambiguous: bool,
) -> None:
    await scenario.resolve()
    scenario.cmd.respond_when(
        lambda args: args[:3] == ["gh", "pr", "comment"],
        returncode=1,
        stderr="connection reset by peer" if ambiguous else "HTTP 403: permission denied",
    )
    scenario.restart(reviewer_rereview_wait_seconds=10)
    await scenario.poll(_payload(), _payload())

    assert scenario.posts == [_BODY]
    [event] = await scenario.events()
    if ambiguous:
        assert event.reason_code == "REVIEWER_REREVIEW_REQUESTED"
        assert event.payload["delivery"] == "unconfirmed"
        assert isinstance(scenario.actions[-1], WaitForCI)
        scenario.now += timedelta(seconds=10)
        await scenario.poll(_payload())
    else:
        assert event.reason_code == "REVIEWER_REREVIEW_SEND_FAILED"
        assert event.payload["delivery"] == "rejected"
    assert isinstance(scenario.actions[-1], NotifyHuman)
    assert scenario.posts == [_BODY]


async def test_reservation_survives_cancellation_before_delivery(scenario: _Scenario) -> None:
    await scenario.resolve()
    scenario.restart(reviewer_rereview_wait_seconds=10)
    with (
        patch.object(scenario.runner._deps.gh, "post_comment", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        await scenario.poll(_payload(), cancel_during_action=True)

    scenario.restart()
    await scenario.poll(_payload())
    assert scenario.posts == []
    assert scenario.actions[-1] == WaitForCI(
        reason="reviewer_rereview", wait_until=_NOW + timedelta(seconds=10)
    )
    scenario.now += timedelta(seconds=10)
    await scenario.poll(_payload())
    assert isinstance(scenario.actions[-1], NotifyHuman)
    assert [event.reason_code for event in await scenario.events()] == [
        "REVIEWER_REREVIEW_WAIT_EXPIRED"
    ]


async def test_a_partial_rerun_releases_only_the_completed_context(scenario: _Scenario) -> None:
    await scenario.resolve()
    second = _check(name="Greptile detail", run_id="second-check")
    await scenario.poll(_payload(contexts=[_check(), second]))
    scenario.now += timedelta(seconds=20)
    first_completed = _check(conclusion="SUCCESS", completed_at=scenario.now)
    await scenario.poll(_payload(contexts=[first_completed, second]))
    assert isinstance(scenario.actions[-1], WaitForCI)
    scenario.restart()
    first_failed_again = _check(completed_at=scenario.now)
    await scenario.poll(_payload(contexts=[first_failed_again, second]))
    assert isinstance(scenario.actions[-1], NotifyHuman)
    assert scenario.posts == [_BODY]


@pytest.mark.parametrize("owner_changed", [False, True])
async def test_only_current_unreserved_owner_can_send(
    scenario: _Scenario,
    owner_changed: bool,
) -> None:
    await scenario.resolve()
    runner = scenario.runner
    workspace = await runner._load_workspace(scenario.workspace_id)
    stale = runner._load_state(workspace)
    current = runner._load_state(workspace)
    repo = RepoRef(owner="example", name="widgets")
    scenario.cmd.queue_result(stdout=_payload())
    status = await runner._deps.gh.fetch_pr_status(repo=repo, pr_number=42, base_behind_count=0)

    kwargs = {
        "workspace_id": scenario.workspace_id,
        "repo": repo,
        "status": status,
        "monitor_log": None,
    }
    if owner_changed:
        async with scenario.factory() as session:
            row = await WorkspaceRepository(session).get_for_update(scenario.workspace_id)
            assert row is not None
            row.monitor_claimed_by = "new-owner"
            await session.commit()
        await observe_reviewer_rereview(runner, state=stale, **kwargs)
        assert stale.monitor_writes_suppressed
        assert scenario.posts == []
        runner = scenario.restart()
        runner._monitor_owner_id = "new-owner"

    _, deadline = await observe_reviewer_rereview(runner, state=current, **kwargs)
    assert deadline == _NOW + timedelta(seconds=900)
    # Even another snapshot taken before the reservation sees the winner's deadline.
    stale = MonitorState(threads_addressed_ids=dict(workspace.monitor_threads_addressed))
    _, stale_deadline = await observe_reviewer_rereview(runner, state=stale, **kwargs)
    assert stale_deadline == deadline
    assert scenario.posts == [_BODY]
    assert len(await scenario.events()) == 1


async def test_green_result_after_the_deadline_still_uses_normal_merge_gates(
    scenario: _Scenario,
) -> None:
    await scenario.resolve()
    scenario.restart(reviewer_rereview_wait_seconds=10)
    await scenario.poll(_payload())
    scenario.now += timedelta(seconds=20)
    await scenario.poll(
        _payload(
            contexts=[_check(conclusion="SUCCESS", completed_at=scenario.now)],
            check_state="SUCCESS",
        ),
    )
    assert isinstance(scenario.actions[-1], Merge)
    assert [event.reason_code for event in await scenario.events()] == [
        "REVIEWER_REREVIEW_REQUESTED",
        "REVIEWER_REREVIEW_WAIT_EXPIRED",
    ]


async def test_wrong_pull_request_cannot_reserve_a_comment(scenario: _Scenario) -> None:
    await scenario.resolve()
    runner = scenario.runner
    state = runner._load_state(await runner._load_workspace(scenario.workspace_id))
    repo = RepoRef(owner="example", name="widgets")
    scenario.cmd.queue_result(stdout=_payload())
    status = await runner._deps.gh.fetch_pr_status(repo=repo, pr_number=42, base_behind_count=0)

    _, deadline = await observe_reviewer_rereview(
        runner,
        workspace_id=scenario.workspace_id,
        repo=repo,
        status=replace(status, number=43),
        state=state,
        monitor_log=None,
    )
    assert deadline is None
    assert state.monitor_writes_suppressed
    assert scenario.posts == []
    assert await scenario.events() == []
