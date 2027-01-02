"""Codex host file-auth expiry gate for local PR monitor adoption."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Literal, NoReturn

from awf.api.schemas import PullRequestMonitorAdoptionRequest
from awf.common.config import Settings
from awf.db.enums import AgentRuntime
from awf.service.pr_monitor_adoption_helpers import (
    PRMonitorAdoptionError,
    _requested_agent_policy,
)

_CODEX_FILE_AUTH_EXPIRED = "CODEX_FILE_AUTH_EXPIRED"


def _launch_probe_not_run(
    args: list[str],
    *,
    check: bool,
    capture_output: bool,
    text: Literal[True],
    timeout: float,
    env: Mapping[str, str],
) -> NoReturn:
    # Adoption acts only on the offline file-auth expiry signal, which the
    # preflight decides before any launch probe. Never spawn the runtime-CLI
    # docker probe whose result adoption would discard.
    del args, check, capture_output, text, timeout, env
    raise FileNotFoundError("adoption does not run provider launch probes")


async def _raise_if_codex_file_auth_expired(
    settings: Settings, request: PullRequestMonitorAdoptionRequest
) -> None:
    """Refuse a new local codex adoption when the host Codex access token expired.

    Only ``CODEX_FILE_AUTH_EXPIRED`` refuses: with ``profile_ref=auto`` the repo
    profile (which may supply credentials) is unresolved until provisioning, so
    a missing credential or any other readiness reason must not block adoption.
    Nothing is persisted; hosted adoption never uses the local host Codex file.
    """
    if (
        request.agent != AgentRuntime.codex
        or request.hosted is not None
        or request.execution.mode != "local"
    ):
        return
    from awf.service.doctor.reasons import reason_text_for_code  # noqa: PLC0415
    from awf.service.workspaces_create import (  # noqa: PLC0415
        _selected_provider_preflight_for_task_async,
    )

    preflight = await _selected_provider_preflight_for_task_async(
        settings,
        agent=request.agent,
        task_policy=_requested_agent_policy(request),
        override=False,
        override_reason=None,
        provider_environ=os.environ,
        run_subprocess=_launch_probe_not_run,
        http_get=None,
    )
    if (
        preflight.get("blocks_launch") is not True
        or preflight.get("reason_code") != _CODEX_FILE_AUTH_EXPIRED
    ):
        return
    reason = reason_text_for_code(_CODEX_FILE_AUTH_EXPIRED)
    # Static catalog entry pinned by the doctor reason-catalog tests.
    assert reason is not None
    raise PRMonitorAdoptionError(
        error_code="PROVIDER_READINESS_PRECHECK_FAILED",
        message=f"{preflight.get('message')} {reason.action}",
        status_code=503,
        detail={"provider_readiness_preflight": dict(preflight)},
    )
