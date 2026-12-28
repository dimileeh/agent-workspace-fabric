"""First-class adoption of existing GitHub PRs into AWF monitoring."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from awf.api.schemas import (
    PullRequestMonitorAdoptionRequest,
    PullRequestMonitorAdoptionResponse,
)
from awf.common.auto_merge import (
    auto_merge_intent_from_policy,
    auto_merge_is_resolved,
    seed_auto_merge,
)
from awf.common.config import Settings, get_settings
from awf.common.github_client import (
    PullRequestAdoptionMetadata,
    PullRequestMetadataError,
    RepoRef,
)
from awf.common.workspace_policy import pr_adoption_execution_policy
from awf.db.enums import OperationStatus, OperationType
from awf.db.models import MergeCandidate, Operation, Task, Workspace
from awf.db.repositories import (
    MergeCandidateRepository,
    OperationRepository,
    QueueDecisionRepository,
    ResourceReservationRepository,
    TaskAttemptRepository,
    TaskExternalIdConflictError,
    TaskRepository,
    ValidationRunRepository,
    WorkspaceRepository,
)
from awf.hosted_node.identity import MaterialDeniedError
from awf.hosted_node.lifecycle_operations import (
    admission_environment,
    authority_for,
    check_task_join,
    lock_materials,
    new_destination,
    reject_pr_attention,
    require_source_quiet,
)
from awf.hosted_node.lifecycle_reauthorization import historical_source
from awf.hosted_node.runtime_schemas import POLICY_KEY, association_matches
from awf.runtime.operator_hints import (
    build_pending_operator_hint_payload,
    persist_operator_hint,
    utcnow,
)
from awf.runtime.pr_monitor import OperatorHint
from awf.service.node_identity import effective_worker_node_id
from awf.service.pr_monitor_adoption_codex_preflight import (
    _raise_if_codex_file_auth_expired,
)
from awf.service.pr_monitor_adoption_cursor_preflight import (
    _cursor_auto_mode_provider_preflight,
)
from awf.service.pr_monitor_adoption_helpers import (
    _LIVE_ADOPTION_STATUSES as _LIVE_ADOPTION_STATUSES,
)
from awf.service.pr_monitor_adoption_helpers import (
    _PR_ADOPTION_ERROR_CODE_CONTRACT as _PR_ADOPTION_ERROR_CODE_CONTRACT,
)
from awf.service.pr_monitor_adoption_helpers import (
    _SUPERSEDED_EXTERNAL_ID_ALLOCATION_ATTEMPTS,
    PR_ADOPTION_ADMITTED_REASON,
    PR_ADOPTION_OPERATION_ACTION,
    PR_ADOPTION_REQUESTED_EVENT_TYPE,
    PR_ADOPTION_REQUESTED_REASON,
    PR_ADOPTION_SUPERSEDED_EVENT_TYPE,
    PR_ADOPTION_SUPERSEDED_REASON,
    PR_ADOPTION_TASK_KIND,
    _adoption_generation_external_id,
    _adoption_lineage_payload,
    _adoption_owns_task_identity,
    _adoption_policy,
    _adoption_repo_url,
    _adoption_task_policy,
    _adoption_task_prompt,
    _adoption_workspace_is_resumable,
    _allocate_superseded_adoption_idempotency_key,
    _default_metadata_fetcher,
    _effective_adoption_external_id,
    _github_repo_url_like,
    _log,
    _metadata_error_status_code,
    _next_adoption_task_idempotency_key,
    _normalize_request_identity,
    _optional_str,
    _raise_if_adoption_forge_mismatch,
    _raise_if_existing_workspace_is_not_requested_adoption,
    _raise_if_hosted_delegation_unconfigured,
    _raise_if_policy_conflicts,
    _raise_if_unsupported_agent,
    _redacted_optional_text,
    _release_superseded_adoption_external_id,
    _requested_execution_policy,
    _requested_inline_profile_policy,
    _select_live_adoption_workspace,
    _task_external_id_conflict_error,
    _task_has_existing_attempt,
    _task_has_shared_ownership_attempt,
    _terminal_adoption_lineage,
    _workspace_status_for_response,
)
from awf.service.pr_monitor_adoption_helpers import (
    PRMonitorAdoptionError as PRMonitorAdoptionError,
)
from awf.service.pr_monitor_adoption_helpers import (
    _adoption_auto_merge_conflicts as _adoption_auto_merge_conflicts,
)
from awf.service.pr_monitor_adoption_helpers import (
    _adoption_auto_merge_intent as _adoption_auto_merge_intent,
)
from awf.service.pr_monitor_adoption_helpers import (
    _adoption_external_id as _adoption_external_id,
)
from awf.service.pr_monitor_adoption_helpers import (
    _adoption_generation_suffix as _adoption_generation_suffix,
)
from awf.service.pr_monitor_adoption_helpers import (
    _inline_profile_name as _inline_profile_name,
)
from awf.service.pr_monitor_adoption_helpers import (
    _is_superseded_adoption_external_id as _is_superseded_adoption_external_id,
)
from awf.service.pr_monitor_adoption_helpers import (
    _next_adoption_workspace_idempotency_key as _next_adoption_workspace_idempotency_key,
)
from awf.service.pr_monitor_adoption_helpers import (
    _optional_int as _optional_int,
)
from awf.service.pr_monitor_adoption_helpers import (
    _raise_if_repo_identity_conflicts as _raise_if_repo_identity_conflicts,
)
from awf.service.pr_monitor_adoption_helpers import (
    _requested_agent_policy as _requested_agent_policy,
)
from awf.service.pr_monitor_adoption_helpers import (
    _superseded_adoption_external_id as _superseded_adoption_external_id,
)
from awf.service.pr_monitor_adoption_helpers import (
    _superseded_adoption_idempotency_key as _superseded_adoption_idempotency_key,
)
from awf.service.pr_monitor_adoption_helpers import (
    _task_external_id_family_idempotency_keys as _task_external_id_family_idempotency_keys,
)
from awf.service.pr_monitor_adoption_helpers import (
    _task_external_id_occupied as _task_external_id_occupied,
)
from awf.service.pr_monitor_adoption_helpers import (
    pr_adoption_idempotency_key as pr_adoption_idempotency_key,
)
from awf.service.pr_monitor_adoption_seed import (
    PR_ADOPTION_OPERATOR_HINT_REASON,
    PR_ADOPTION_SEEDED_EVENT_TYPE,
    PR_ADOPTION_SEEDED_REASON,
    head_continuity_established,
    seedable_monitor_state,
)
from awf.service.scheduler import scheduler_score_from_workspace
from awf.service.validation_observability import validation_freshness_summary


class PullRequestMonitorAdoptionService:
    """Shared domain service for REST, CLI-backed scripts, and MCP."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        metadata_fetcher: Callable[..., Awaitable[PullRequestAdoptionMetadata]] | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._session = session
        self._settings = settings or get_settings()
        self._metadata_fetcher = metadata_fetcher or _default_metadata_fetcher

    async def adopt(
        self,
        request: PullRequestMonitorAdoptionRequest,
    ) -> PullRequestMonitorAdoptionResponse:
        repo, pr_number = _normalize_request_identity(request)
        hosted_authority = authority_for(
            self._session, request.hosted or request.source_workspace_id
        )
        if hosted_authority is not None:
            if request.hosted is None:
                raise MaterialDeniedError("HOSTED_WORKSPACE_REQUIRED", 422)
            if request.execution.mode != "local":
                raise MaterialDeniedError("HOSTED_EXECUTION_MODE_MISMATCH", 422)
            if request.source_workspace_id:
                source = await self._session.get(Workspace, request.source_workspace_id)
                await historical_source(
                    self._session,
                    hosted_authority,
                    source,
                    request.hosted.credentials.agent.namespace,
                )
                assert source is not None
                source_repo = RepoRef.from_url(source.repo_url)
                if (
                    source_repo.forge != repo.forge
                    or source_repo.slug().lower() != repo.slug().lower()
                    or (source.pr_number is not None and source.pr_number != pr_number)
                ):
                    raise MaterialDeniedError("HOSTED_SOURCE_REPOSITORY_MISMATCH", 403)
            material = await hosted_authority.materials(
                request.hosted, request.agent.value, current=True
            )
            if self._metadata_fetcher is _default_metadata_fetcher:
                self._metadata_fetcher = partial(
                    _default_metadata_fetcher,
                    provider_environ=admission_environment(
                        hosted_authority, self._settings, material.environment
                    ),
                )
        elif self._settings.hosted_node is not None:
            raise MaterialDeniedError("HOSTED_RUNTIME_INTEGRATION_REQUIRED", 403)
        _raise_if_hosted_delegation_unconfigured(request, self._settings)
        idempotency_key = pr_adoption_idempotency_key(
            repo_slug=repo.slug(),
            pr_number=pr_number,
        )
        # History lookup stays on the deterministic generated adoption id even when
        # the caller supplies an explicit external_id (policy/persistence only).
        history_external_id = _adoption_external_id(repo_slug=repo.slug(), pr_number=pr_number)
        effective_external_id = _effective_adoption_external_id(
            request,
            repo_slug=repo.slug(),
            pr_number=pr_number,
        )
        workspace_repo = WorkspaceRepository(self._session)
        await workspace_repo.acquire_idempotency_key_lock(idempotency_key)
        # Re-read under the transaction lock so a concurrent adopter that won
        # the race attaches here instead of surfacing the unique constraint.
        adoption_history = await workspace_repo.list_pr_adoption_history(
            task_external_id=history_external_id,
            idempotency_key=idempotency_key,
            task_kind=PR_ADOPTION_TASK_KIND,
            repo_slug=repo.slug(),
            pr_number=pr_number,
        )
        for previous in adoption_history:
            if hosted_authority is not None:
                assert request.hosted is not None
                await historical_source(
                    self._session,
                    hosted_authority,
                    previous,
                    request.hosted.credentials.agent.namespace,
                )
            elif isinstance(previous.task_policy, dict) and previous.task_policy.get(POLICY_KEY):
                raise MaterialDeniedError("HOSTED_RUNTIME_INTEGRATION_REQUIRED", 403)
        live_adoption = _select_live_adoption_workspace(adoption_history)
        if live_adoption is not None:
            await self._check_hosted_replay(request, live_adoption)
            _raise_if_adoption_forge_mismatch(live_adoption, repo=repo)
            _raise_if_policy_conflicts(live_adoption, request, repo=repo, pr_number=pr_number)
            return await self._response(live_adoption, attached_existing=True)

        existing = await workspace_repo.get_by_idempotency_key(idempotency_key)
        if existing is not None:
            _raise_if_adoption_forge_mismatch(existing, repo=repo)
            _raise_if_existing_workspace_is_not_requested_adoption(
                existing,
                repo=repo,
                pr_number=pr_number,
            )
            if _adoption_workspace_is_resumable(existing):
                await self._check_hosted_replay(request, existing)
                _raise_if_policy_conflicts(existing, request, repo=repo, pr_number=pr_number)
                return await self._response(existing, attached_existing=True)

        _raise_if_unsupported_agent(request)
        provider_readiness_preflight = await _cursor_auto_mode_provider_preflight(
            self._settings,
            request,
        )
        await _raise_if_codex_file_auth_expired(self._settings, request)

        metadata = await self._fetch_metadata(repo=repo, pr_number=pr_number)
        if hosted_authority is not None:
            assert request.hosted is not None
            if request.source_workspace_id:
                source = await self._session.get(
                    Workspace,
                    request.source_workspace_id,
                    populate_existing=True,
                    with_for_update=True,
                )
                await historical_source(
                    self._session,
                    hosted_authority,
                    source,
                    request.hosted.credentials.agent.namespace,
                )
                assert source is not None
                await require_source_quiet(self._session, source)
                source_repo = RepoRef.from_url(source.repo_url)
                if (
                    source_repo.forge != repo.forge
                    or source_repo.slug().lower() != repo.slug().lower()
                    or (source.pr_number is not None and source.pr_number != pr_number)
                ):
                    raise MaterialDeniedError("HOSTED_SOURCE_REPOSITORY_MISMATCH", 403)
            if existing is not None:
                await self._session.refresh(existing, with_for_update=True)
                await historical_source(
                    self._session,
                    hosted_authority,
                    existing,
                    request.hosted.credentials.agent.namespace,
                )
                await require_source_quiet(self._session, existing)
            await new_destination(self._session, hosted_authority, request.hosted)
            await reject_pr_attention(self._session, repo, pr_number)
        previous_terminal_adoptions = await _terminal_adoption_lineage(
            self._session,
            adoption_history,
        )
        # Mutating supersede + create must be atomic: a domain conflict after
        # partial writes must not survive commit (REST JSONResponse / MCP). Use a
        # savepoint so the outer advisory lock stays held until the request txn ends.
        try:
            async with self._session.begin_nested():
                superseded_adoption: dict[str, Any] | None = None
                superseded_workspace: Workspace | None = None
                if existing is not None:
                    superseded_adoption = await self._supersede_previous_adoption(
                        workspace=existing,
                        idempotency_key=idempotency_key,
                        repo=repo,
                        pr_number=pr_number,
                    )
                    superseded_workspace = existing
                workspace = await self._create_adoption_workspace(
                    request=request,
                    repo=repo,
                    metadata=metadata,
                    idempotency_key=idempotency_key,
                    logical_idempotency_key=idempotency_key,
                    previous_terminal_adoptions=previous_terminal_adoptions,
                    superseded_adoption=superseded_adoption,
                    superseded_workspace=superseded_workspace,
                    effective_external_id=effective_external_id,
                    provider_readiness_preflight=provider_readiness_preflight,
                )
        except TaskExternalIdConflictError as exc:
            raise _task_external_id_conflict_error(exc) from exc
        return await self._response(workspace, attached_existing=False)

    async def _check_hosted_replay(
        self, request: PullRequestMonitorAdoptionRequest, row: Workspace
    ) -> None:
        policy = row.task_policy if isinstance(row.task_policy, dict) else {}
        if not association_matches(policy.get(POLICY_KEY), request.hosted):
            raise MaterialDeniedError("HOSTED_WORKSPACE_ID_CONFLICT", 409)
        if (
            request.hosted is not None
            and policy.get("hosted_source_workspace_id") != request.source_workspace_id
        ):
            raise MaterialDeniedError("HOSTED_SOURCE_WORKSPACE_CONFLICT", 409)
        authority = authority_for(self._session, request.hosted)
        if authority is not None:
            assert request.hosted is not None
            await lock_materials(self._session, authority, request.hosted)

    async def _supersede_previous_adoption(
        self,
        *,
        workspace: Workspace,
        idempotency_key: str,
        repo: RepoRef,
        pr_number: int,
    ) -> dict[str, Any]:
        previous_idempotency_key = workspace.idempotency_key
        workspace_id = workspace.id
        previous_status = workspace.status
        # Resolve ownership before rewriting identity. Assigning a colliding
        # superseded idempotency key before these SELECTs would autoflush into
        # uq_workspaces_idempotency_key outside the savepoint retry loop.
        previous_workspace_external_id = workspace.task_external_id
        owned_task: Task | None = None
        previous_task_external_id: str | None = None
        previous_task_idempotency_key: str | None = None
        attempt = await TaskAttemptRepository(self._session).get_by_workspace_id(workspace_id)
        if attempt is not None:
            task = await TaskRepository(self._session).get(attempt.task_id)
            if task is not None and await _adoption_owns_task_identity(
                self._session,
                task,
                adoption_idempotency_key=idempotency_key,
                workspace_id=workspace_id,
            ):
                # Only rewrite identity on adoption-owned tasks. A joined
                # same-scope source task keeps its external_id / key so prior
                # attempts and future lookups stay intact — including when
                # reuse stamped a null source key with the adoption key.
                owned_task = task
                previous_task_external_id = task.external_id
                previous_task_idempotency_key = task.idempotency_key

        # Probe + savepoint-retry both idempotency and external_id namespaces so
        # an occupied (or concurrently claimed) preferred superseded slot does
        # not raise an unhandled IntegrityError on flush and wedge re-adoptions.
        last_integrity_error: IntegrityError | None = None
        superseded_idempotency_key: str | None = None
        for _ in range(_SUPERSEDED_EXTERNAL_ID_ALLOCATION_ATTEMPTS):
            try:
                # Nested savepoint: recover unique-constraint races the same way
                # TaskRepository.create_or_get does, without poisoning the outer
                # adoption savepoint / advisory-lock transaction.
                async with self._session.begin_nested():
                    superseded_idempotency_key = (
                        await _allocate_superseded_adoption_idempotency_key(
                            self._session,
                            idempotency_key=idempotency_key,
                            workspace_id=workspace_id,
                        )
                    )
                    workspace.idempotency_key = superseded_idempotency_key
                    if owned_task is not None:
                        owned_task.idempotency_key = superseded_idempotency_key
                    # Matching prior IDs must share one allocation. Separate
                    # occupancy probes can see preferred free then occupied
                    # between awaits; workspace.task_external_id is not under
                    # uq_tasks_external_id, so flush would keep divergent slots.
                    if (
                        owned_task is not None
                        and previous_task_external_id == previous_workspace_external_id
                    ):
                        released_external_id = await _release_superseded_adoption_external_id(
                            self._session,
                            previous_workspace_external_id,
                            workspace_id=workspace_id,
                        )
                        workspace.task_external_id = released_external_id
                        owned_task.external_id = released_external_id
                    else:
                        workspace.task_external_id = await _release_superseded_adoption_external_id(
                            self._session,
                            previous_workspace_external_id,
                            workspace_id=workspace_id,
                        )
                        if owned_task is not None:
                            owned_task.external_id = await _release_superseded_adoption_external_id(
                                self._session,
                                previous_task_external_id,
                                workspace_id=workspace_id,
                            )
                    await WorkspaceRepository(self._session).advance_workspace_version(workspace)
                    await self._session.flush()
                break
            except IntegrityError as exc:
                # Savepoint rollback undoes the DB write, but ORM attributes still
                # hold the colliding candidate. Revert before the next probe so a
                # SELECT autoflush cannot re-emit the conflict outside the savepoint.
                workspace.idempotency_key = previous_idempotency_key
                workspace.task_external_id = previous_workspace_external_id
                if owned_task is not None:
                    owned_task.idempotency_key = previous_task_idempotency_key
                    owned_task.external_id = previous_task_external_id
                last_integrity_error = exc
                continue
        else:
            raise PRMonitorAdoptionError(
                error_code="TASK_EXTERNAL_ID_CONFLICT",
                message=(
                    "Unable to allocate a free superseded identity slot; "
                    "retry after clearing colliding idempotency keys or "
                    "external task IDs."
                ),
                detail={"workspace_id": workspace_id},
            ) from last_integrity_error

        return {
            "reason_code": PR_ADOPTION_SUPERSEDED_REASON,
            "repo_slug": repo.slug(),
            "pr_number": pr_number,
            "previous_workspace_id": workspace_id,
            "previous_status": previous_status,
            "previous_idempotency_key": previous_idempotency_key,
            "superseded_idempotency_key": superseded_idempotency_key,
        }

    async def _fetch_metadata(
        self,
        *,
        repo: RepoRef,
        pr_number: int,
    ) -> PullRequestAdoptionMetadata:
        try:
            metadata = await self._metadata_fetcher(repo=repo, pr_number=pr_number)
        except PullRequestMetadataError as exc:
            raise PRMonitorAdoptionError(
                error_code=exc.reason_code,
                message=exc.message,
                status_code=_metadata_error_status_code(exc.reason_code),
                detail=exc.detail,
            ) from exc
        if metadata.merged:
            raise PRMonitorAdoptionError(
                error_code="PR_ALREADY_MERGED",
                message=f"PR {repo.slug()}#{pr_number} is already merged.",
                detail={
                    "repo_slug": repo.slug(),
                    "pr_number": pr_number,
                    "state": metadata.state,
                },
            )
        if metadata.closed:
            raise PRMonitorAdoptionError(
                error_code="PR_ALREADY_CLOSED",
                message=f"PR {repo.slug()}#{pr_number} is closed.",
                detail={
                    "repo_slug": repo.slug(),
                    "pr_number": pr_number,
                    "state": metadata.state,
                },
            )
        return metadata

    async def _create_adoption_workspace(
        self,
        *,
        request: PullRequestMonitorAdoptionRequest,
        repo: RepoRef,
        metadata: PullRequestAdoptionMetadata,
        idempotency_key: str,
        logical_idempotency_key: str,
        previous_terminal_adoptions: list[dict[str, str | None]],
        superseded_adoption: dict[str, Any] | None = None,
        superseded_workspace: Workspace | None = None,
        effective_external_id: str,
        provider_readiness_preflight: Mapping[str, Any] | None = None,
    ) -> Workspace:
        requested_profile = _requested_inline_profile_policy(request)
        repo_url = _adoption_repo_url(request=request, repo=repo)
        task_policy = _adoption_task_policy(
            repo=repo,
            metadata=metadata,
            request=request,
            repo_url=repo_url,
            lineage=_adoption_lineage_payload(
                logical_idempotency_key=logical_idempotency_key,
                previous_terminal_adoptions=previous_terminal_adoptions,
            ),
        )
        if provider_readiness_preflight is not None:
            task_policy["provider_readiness_preflight"] = dict(provider_readiness_preflight)
        if request.hosted is not None:
            task_policy[POLICY_KEY] = request.hosted.model_dump(mode="json")
            if request.source_workspace_id is not None:
                task_policy["hosted_source_workspace_id"] = request.source_workspace_id
        operator_reason = _redacted_optional_text(request.reason)
        task_class = request.task_class.value if request.task_class is not None else None
        explicit_external_id = request.external_id is not None
        workspace_repo = WorkspaceRepository(self._session)
        workspace = await workspace_repo.create(
            workspace_id=request.hosted.workspace_id if request.hosted else None,
            repo_url=repo_url,
            branch_base=metadata.base_ref,
            task_title=(
                request.task_title
                or metadata.title
                or f"PR monitor adoption: {repo.slug()}#{metadata.number}"
            ),
            task_prompt=request.task_prompt or _adoption_task_prompt(repo=repo, metadata=metadata),
            task_external_id=effective_external_id,
            task_class=task_class,
            task_tag=request.task_tag,
            agent=request.agent.value,
            test_commands=[],
            requires_database=False,
            owned_paths=list(request.owned_paths),
            task_policy=task_policy,
            auto_merge=seed_auto_merge(request.auto_merge),
            initial_review_grace_period_seconds=request.initial_review_grace_period_seconds,
            human_wait_dormant_after_seconds=request.human_wait_dormant_after_seconds,
            profile_ref=request.profile_ref,
            requested_profile=requested_profile,
            idempotency_key=idempotency_key,
            task_kind=PR_ADOPTION_TASK_KIND,
            remote_push_branch=metadata.head_ref,
        )
        workspace.pr_url = metadata.url
        workspace.pr_number = metadata.number
        workspace.base_commit = metadata.base_sha
        workspace.monitor_last_commit_sha = metadata.head_sha
        superseded_payload = (
            {
                **superseded_adoption,
                "replacement_workspace_id": workspace.id,
            }
            if superseded_adoption is not None
            else None
        )

        task_repo = TaskRepository(self._session)

        async def _create_or_get_task(
            *,
            external_id: str | None,
            task_idempotency_key: str | None,
        ) -> Task:
            task = await task_repo.create_or_get(
                repo_url=workspace.repo_url,
                base_branch=workspace.branch_base,
                title=workspace.task_title,
                prompt=workspace.task_prompt,
                external_id=external_id,
                idempotency_key=task_idempotency_key,
                task_class=workspace.task_class,
                owned_paths=list(workspace.owned_paths),
            )
            if request.hosted is not None:
                await check_task_join(self._session, task.id, request.hosted)
            return task

        async def _create_generated_task() -> Task:
            task_external_id = workspace.task_external_id or _adoption_external_id(
                repo_slug=repo.slug(),
                pr_number=metadata.number,
            )
            task_generation_idempotency_key = await _next_adoption_task_idempotency_key(
                self._session,
                logical_idempotency_key=logical_idempotency_key,
                task_external_id=task_external_id,
            )
            workspace.task_external_id = _adoption_generation_external_id(
                repo_slug=repo.slug(),
                pr_number=metadata.number,
                logical_idempotency_key=logical_idempotency_key,
                workspace_idempotency_key=task_generation_idempotency_key,
            )
            return await _create_or_get_task(
                external_id=workspace.task_external_id,
                task_idempotency_key=task_generation_idempotency_key,
            )

        try:
            task = await _create_or_get_task(
                external_id=workspace.task_external_id,
                task_idempotency_key=idempotency_key,
            )
        except TaskExternalIdConflictError:
            if explicit_external_id or not previous_terminal_adoptions:
                raise
            task = await _create_generated_task()
        else:
            terminal_workspace_ids = {
                workspace_id
                for entry in previous_terminal_adoptions
                if (workspace_id := entry.get("workspace_id")) is not None
            }
            if (
                previous_terminal_adoptions
                and task.idempotency_key == logical_idempotency_key
                and await _task_has_existing_attempt(self._session, task.id)
                # Shared ownership (peer adoption or joined same-scope source)
                # preserves the logical key on supersession; rejoin that row
                # instead of treating it as an owned generation slot.
                and not await _task_has_shared_ownership_attempt(
                    self._session,
                    task.id,
                    terminal_workspace_ids=terminal_workspace_ids,
                )
            ):
                if explicit_external_id:
                    raise TaskExternalIdConflictError(effective_external_id, ("external_id",))
                task = await _create_generated_task()
        attempt = await TaskAttemptRepository(self._session).create_for_workspace(
            task=task,
            workspace=workspace,
        )
        node_id = effective_worker_node_id(self._settings)
        hosted_execution = request.execution.mode == "hosted"
        steady_cpu = 0.0 if hosted_execution else self._settings.workspace_steady_cpu
        steady_memory_gb = 0.0 if hosted_execution else self._settings.workspace_steady_memory_gb
        peak_cpu = 0.0 if hosted_execution else self._settings.workspace_peak_cpu
        peak_memory_gb = 0.0 if hosted_execution else self._settings.workspace_peak_memory_gb
        resource_summary: dict[str, Any] = {
            "node_id": node_id,
            "steady_cpu": steady_cpu,
            "steady_memory_gb": steady_memory_gb,
            "peak_cpu": peak_cpu,
            "peak_memory_gb": peak_memory_gb,
            "disk_mb": None,
            "dind_slots": 0,
            "phase": "workspace_lifecycle",
            "dind_mode": "none",
        }
        await ResourceReservationRepository(self._session).create(
            workspace_id=workspace.id,
            attempt_id=attempt.id,
            node_id=node_id,
            steady_cpu=steady_cpu,
            steady_memory_gb=steady_memory_gb,
            peak_cpu=peak_cpu,
            peak_memory_gb=peak_memory_gb,
            disk_mb=None,
            dind_slots=0,
            phase="workspace_lifecycle",
        )
        scheduler_score = scheduler_score_from_workspace(workspace, now=workspace.created_at)
        await QueueDecisionRepository(self._session).create(
            workspace_id=workspace.id,
            task_id=task.id,
            attempt_id=attempt.id,
            decision="admitted",
            reason_code=PR_ADOPTION_ADMITTED_REASON,
            class_priority=scheduler_score.class_priority,
            computed_priority=scheduler_score.effective_score,
            age_boost=scheduler_score.age_boost,
            retry_bonus=scheduler_score.retry_bonus,
            resource_summary=resource_summary,
            overlap_risk_summary={"count": 0, "overlaps": []},
            score_summary=scheduler_score.score_summary,
        )
        operation_payload: dict[str, Any] = {
            "action": PR_ADOPTION_OPERATION_ACTION,
            "repo_slug": repo.slug(),
            "pr_number": metadata.number,
            "pr_url": metadata.url,
            "auto_merge": request.auto_merge,
            "execution": _requested_execution_policy(request),
            "reason": operator_reason,
            "logical_idempotency_key": logical_idempotency_key,
            "workspace_idempotency_key": idempotency_key,
            "previous_terminal_adoptions": previous_terminal_adoptions,
        }
        if superseded_payload is not None:
            operation_payload["superseded_adoption"] = superseded_payload
        operation = await OperationRepository(self._session).create(
            workspace_id=workspace.id,
            operation_type=OperationType.adopt_pr,
            status=OperationStatus.succeeded,
            idempotency_key=idempotency_key,
            payload=operation_payload,
        )
        # Seed the successor's monitor state and arm the operator hint inside the
        # same adoption savepoint as the row insert: the request transaction has
        # not committed yet, so the worker cannot poll/claim this workspace until
        # both are durable. The hint needs ``operation.id`` (it is what
        # ``mark_operator_hint_processed`` records), hence the post-create spot.
        seeded_keys = self._seed_monitor_state_from_predecessor(
            workspace,
            superseded_workspace=superseded_workspace,
        )
        pending_operator_hint = self._arm_adoption_operator_hint(
            workspace,
            hint_text=request.hint,
            operation=operation,
        )
        if pending_operator_hint is not None:
            # Assign a NEW dict rather than mutating ``operation_payload``: the ORM
            # holds that very object as ``operation.payload``, so an in-place edit
            # would make the pre-flush "committed" value compare equal to the new
            # one and the UPDATE would be skipped.
            operation.payload = {
                **operation_payload,
                "pending_operator_hint": pending_operator_hint,
            }
        event_payload: dict[str, Any] = {
            "operation_id": operation.id,
            "repo_slug": repo.slug(),
            "pr_number": metadata.number,
            "pr_url": metadata.url,
            "head_ref": metadata.head_ref,
            "head_repo_slug": metadata.head_repo_slug,
            "head_repo_url": _github_repo_url_like(repo_url, metadata.head_repo_slug),
            "base_ref": metadata.base_ref,
            "head_sha": metadata.head_sha,
            "base_sha": metadata.base_sha,
            "auto_merge": request.auto_merge,
            "execution": _requested_execution_policy(request),
            "reason": operator_reason,
            "logical_idempotency_key": logical_idempotency_key,
            "workspace_idempotency_key": idempotency_key,
            "previous_terminal_adoptions": previous_terminal_adoptions,
        }
        if superseded_payload is not None:
            event_payload["superseded_adoption"] = superseded_payload
        if pending_operator_hint is not None:
            event_payload["pending_operator_hint"] = pending_operator_hint
        await workspace_repo.add_event(
            workspace,
            event_type=PR_ADOPTION_REQUESTED_EVENT_TYPE,
            reason_code=PR_ADOPTION_REQUESTED_REASON,
            payload=event_payload,
        )
        if seeded_keys and superseded_workspace is not None:
            seeded_payload: dict[str, Any] = {
                "reason_code": PR_ADOPTION_SEEDED_REASON,
                "predecessor_workspace_id": superseded_workspace.id,
                "copied_keys": seeded_keys,
                "copied_key_count": len(seeded_keys),
                "repo_slug": repo.slug(),
                "pr_number": metadata.number,
                "operation_id": operation.id,
            }
            await workspace_repo.add_event(
                workspace,
                event_type=PR_ADOPTION_SEEDED_EVENT_TYPE,
                reason_code=PR_ADOPTION_SEEDED_REASON,
                payload=seeded_payload,
            )
            _log.info(
                "pr_monitor_adoption.seeded_from_predecessor",
                workspace_id=workspace.id,
                **seeded_payload,
            )
        if superseded_workspace is not None and superseded_payload is not None:
            await workspace_repo.add_event(
                superseded_workspace,
                event_type=PR_ADOPTION_SUPERSEDED_EVENT_TYPE,
                reason_code=PR_ADOPTION_SUPERSEDED_REASON,
                payload=superseded_payload,
            )
            _log.info(
                "pr_monitor_adoption.superseded_terminal_workspace",
                **superseded_payload,
            )
        await self._session.flush()
        return workspace

    def _seed_monitor_state_from_predecessor(
        self,
        workspace: Workspace,
        *,
        superseded_workspace: Workspace | None,
    ) -> list[str]:
        """Copy the allowlisted comment dispositions from a terminal predecessor.

        Returns the sorted copied keys (empty when there is no predecessor or it
        held nothing copyable) so the caller can decide whether the seeded event
        is warranted — the event is evidence of a *copy*, not of a supersede.

        ``workspace.monitor_last_commit_sha`` is the freshly fetched PR head and
        the predecessor's is the head it last processed; when they diverge the
        branch moved under the predecessor's verdicts, so the head-dependent
        ``fix_committed`` / ``false_positive`` entries are dropped and re-triaged
        rather than trusted; a bound ``fixed`` disposition crosses live pending
        the successor's check that its commits are in the adopted head (#1138).
        """
        if superseded_workspace is None:
            return []
        seeded = seedable_monitor_state(
            superseded_workspace.monitor_threads_addressed,
            head_continuity=head_continuity_established(
                adopted_head_sha=workspace.monitor_last_commit_sha,
                predecessor_head_sha=superseded_workspace.monitor_last_commit_sha,
            ),
            adopted_head_sha=workspace.monitor_last_commit_sha,
        )
        if not seeded:
            return []
        monitor_state = dict(workspace.monitor_threads_addressed or {})
        monitor_state.update(seeded)
        workspace.monitor_threads_addressed = monitor_state
        return list(seeded)

    def _arm_adoption_operator_hint(
        self,
        workspace: Workspace,
        *,
        hint_text: str | None,
        operation: Operation,
    ) -> dict[str, object] | None:
        """Arm the optional adoption ``hint`` as a PENDING monitor operator hint.

        Mirrors ``guide_workspace``: the directive lands in
        ``monitor_threads_addressed`` so ``decide()`` returns
        ``AddressOperatorHint`` at gate 2 — ahead of ``AddressComments``
        (gate 3) and every gate after it, but *behind* gate 1's ``SyncBase``.
        An adopted PR that is behind its base (or BEHIND / DIRTY) therefore
        integrates the base first — including, on DIRTY, a conflict-resolution
        agent pass — and consumes the hint on a later iteration. The hint is a
        repair directive for the agent, not a pre-sync policy constraint, and it
        cannot restrict what base synchronization touches. That ordering is
        deliberate: a hint repair commit pushed onto a stale head is rejected
        non-fast-forward, so the hint would re-enter the same cycle forever. It
        is pinned by
        ``test_pending_operator_hint_does_not_block_sync_base_for_stale_pr``.
        The schema already normalizes a blank directive to ``None``, so a hollow
        hint can never arm a cycle with nothing for the agent to act on.
        """
        if not hint_text:
            return None
        hint = OperatorHint(
            reason=hint_text,
            directive=hint_text,
            operation_id=operation.id,
            requested_at=utcnow().isoformat(),
            reason_code=PR_ADOPTION_OPERATOR_HINT_REASON,
            status="pending",
        )
        monitor_state = dict(workspace.monitor_threads_addressed or {})
        persist_operator_hint(monitor_state, hint)
        workspace.monitor_threads_addressed = monitor_state
        payload = build_pending_operator_hint_payload(hint)
        # Operator-authored free text reaches the audit trail here; redact the two
        # text fields the way the adoption ``reason`` is redacted. Both are built
        # from the same non-empty ``hint_text``, so one redaction covers both. The
        # PERSISTED hint stays verbatim — it is the agent's instruction.
        redacted_hint_text = _redacted_optional_text(hint_text)
        payload["reason"] = redacted_hint_text
        payload["directive"] = redacted_hint_text
        return payload

    async def _response(
        self,
        workspace: Workspace,
        *,
        attached_existing: bool,
    ) -> PullRequestMonitorAdoptionResponse:
        attempt = await TaskAttemptRepository(self._session).get_by_workspace_id(workspace.id)
        candidate: MergeCandidate | None = None
        if attempt is not None:
            candidate = await MergeCandidateRepository(self._session).get_by_attempt_id(attempt.id)
        validation_runs = await ValidationRunRepository(self._session).list_for_workspace(
            workspace.id
        )
        adoption = _adoption_policy(workspace)
        repo_slug = str(adoption.get("repo_slug") or RepoRef.from_url(workspace.repo_url).slug())
        pr_number = int(adoption.get("pr_number") or workspace.pr_number or 0)
        pr_url = str(adoption.get("pr_url") or workspace.pr_url or "")
        # The persisted ``auto_merge`` column is only authoritative once the
        # provisioner has resolved it against the materialized profile; before then
        # it is the provisional seed, which lies for an adoption that omitted an
        # explicit intent and whose (trusted) profile resolves ``monitor.auto_merge``
        # on. ``auto_merge_is_resolved`` owns that rule (shared with the workspace
        # GET/list projection), so report ``None`` rather than a false ``manual``
        # policy while the setting is still unresolved.
        auto_merge_intent = auto_merge_intent_from_policy(workspace.task_policy)
        auto_merge_resolved = auto_merge_is_resolved(workspace.status, workspace.task_policy)
        auto_merge_value: bool | None = workspace.auto_merge if auto_merge_resolved else None
        return PullRequestMonitorAdoptionResponse(
            workspace_id=workspace.id,
            status=_workspace_status_for_response(workspace.status),
            version=workspace.version,
            task_id=attempt.task_id if attempt is not None else None,
            attempt_id=attempt.id if attempt is not None else None,
            candidate_id=candidate.id if candidate is not None else None,
            repo_slug=repo_slug,
            repo_url=workspace.repo_url,
            pr_number=pr_number,
            pr_url=pr_url,
            head_ref=str(adoption.get("head_ref") or workspace.remote_push_branch or ""),
            base_ref=str(adoption.get("base_ref") or workspace.branch_base),
            head_sha=_optional_str(adoption.get("head_sha")) or workspace.monitor_last_commit_sha,
            base_sha=_optional_str(adoption.get("base_sha")),
            auto_merge=auto_merge_value,
            monitor_policy={
                "auto_merge": auto_merge_value,
                "auto_merge_intent": auto_merge_intent,
                "auto_merge_resolved": auto_merge_resolved,
                "initial_review_grace_period_seconds": (
                    workspace.initial_review_grace_period_seconds
                ),
                "execution": pr_adoption_execution_policy(workspace.task_policy),
                "human_wait_dormant_after_seconds": workspace.human_wait_dormant_after_seconds,
            },
            attached_existing=attached_existing,
            validation_provenance=validation_freshness_summary(
                workspace,
                validation_runs,
                candidate=candidate,
            ),
            status_url=f"/v1/workspaces/{workspace.id}",
            events_url=f"/v1/workspaces/{workspace.id}/events",
            logs_url=f"/v1/workspaces/{workspace.id}/logs",
        )
