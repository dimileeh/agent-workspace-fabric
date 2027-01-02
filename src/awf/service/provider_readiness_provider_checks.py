"""Per-provider credential check helpers for provider readiness.

Extracted from ``provider_readiness`` to keep each first-party module under the
maintainability line limit. Each ``_check_*`` helper inspects the credential and
runtime-CLI signals for a single non-OpenCode provider (GitHub, Codex, Claude,
Cursor, Antigravity) and returns a ``_provider_result`` payload. They sit alongside the
``_check_docker_provider``/``_check_grok``/``_check_opencode`` helpers in
``provider_readiness_helpers`` conceptually, but depend on credential helpers,
constants, and redaction helpers reachable through ``provider_readiness`` — all
imported at module end to mirror the established late-binding import ordering.
"""

from __future__ import annotations

import base64
import json
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from time import time
from typing import Any

from awf.node.auth_mounts import (
    claude_auth_isolation_label,
    force_copy_isolation_requested,
    overlay_path_has_reserved_chars,
    overlay_unexpectedly_unavailable,
)
from awf.service.config import ServiceSettings


def _check_github(
    settings: ServiceSettings,
    *,
    environ: Mapping[str, str],
    host_home: Path,
    strict: bool,
    run_subprocess: SubprocessRun,
    secrets: frozenset[str],
) -> dict[str, Any]:
    token, token_signal = _github_token(settings, environ)
    if not token:
        if (host_home / ".config" / "gh").exists():
            return _provider_result(
                ok=False,
                strict=strict,
                reason="GITHUB_KEYRING_ONLY_NOT_VISIBLE_IN_COMPOSE",
                message=(
                    "GitHub CLI config is visible, but local service containers cannot "
                    "use keychain-only gh auth. Set AWF_GITHUB_TOKEN or GH_TOKEN in the "
                    "Compose environment."
                ),
                action=(
                    'Run `export AWF_GITHUB_TOKEN="$(gh auth token)"` before '
                    "starting Compose, or put AWF_GITHUB_TOKEN/GH_TOKEN in "
                    "root .env."
                ),
                signals=["~/.config/gh"],
                secrets=secrets,
                credential_sources=[
                    _credential_source(
                        type_="path",
                        signal="~/.config/gh",
                        credential_scope="read_only_host_path",
                        isolation="read_only_bind",
                    )
                ],
                credential_scope="read_only_host_path",
                isolation="read_only_bind",
            )
        return _provider_result(
            ok=False,
            strict=strict,
            reason="GITHUB_TOKEN_ENV_MISSING",
            message=(
                "No service-visible GitHub token was found. Set AWF_GITHUB_TOKEN, "
                "GH_TOKEN, or GITHUB_TOKEN so AWF can create PRs, comment, and merge."
            ),
            action="Set AWF_GITHUB_TOKEN from `gh auth token` before starting the service.",
            secrets=secrets,
            credential_scope="not_observed",
            isolation="none",
        )

    gh_env = {**dict(environ), "AWF_GITHUB_TOKEN": token, "GH_TOKEN": token, "GITHUB_TOKEN": token}
    token_source = _credential_source(
        type_="env",
        signal=token_signal,
        credential_scope="static_env_token",
        isolation="service_env",
    )
    token_warnings = [
        _security_warning(
            "STATIC_TOKEN_FALLBACK",
            f"GitHub auth is supplied by static service environment variable {token_signal}.",
        )
    ]
    args = ["gh", "auth", "status", "--hostname", "github.com"]
    try:
        result = run_subprocess(
            args,
            check=False,
            capture_output=True,
            text=True,
            timeout=_GITHUB_TIMEOUT_SECONDS,
            env=gh_env,
        )
    except FileNotFoundError:
        return _provider_result(
            ok=False,
            strict=strict,
            reason="GITHUB_CLI_NOT_FOUND",
            message="GitHub token is present, but the gh CLI is not installed in the service.",
            action="Install gh in the service image or rebuild docker/control-plane.Dockerfile.",
            signals=[token_signal],
            capabilities=["pr_create", "comment", "merge"],
            secrets=secrets,
            credential_sources=[token_source],
            credential_scope="static_env_token",
            isolation="service_env",
            warnings=token_warnings,
        )
    except subprocess.TimeoutExpired:
        return _provider_result(
            ok=False,
            strict=strict,
            reason="GITHUB_AUTH_TIMEOUT",
            message=f"`gh auth status` exceeded {_GITHUB_TIMEOUT_SECONDS:g}s.",
            signals=[token_signal, "gh auth status"],
            capabilities=["pr_create", "comment", "merge"],
            secrets=secrets,
            credential_sources=[token_source],
            credential_scope="static_env_token",
            isolation="service_env",
            warnings=token_warnings,
        )
    except Exception as exc:
        _log_redacted_exception(
            "provider_readiness.github_auth_check_exception",
            exc,
            secrets,
        )
        return _provider_result(
            ok=False,
            strict=strict,
            reason="GITHUB_AUTH_UNUSABLE",
            message="GitHub CLI auth check failed before it could complete.",
            detail=f"{type(exc).__name__}: {exc}",
            signals=[token_signal, "gh auth status"],
            capabilities=["pr_create", "comment", "merge"],
            secrets=secrets,
            credential_sources=[token_source],
            credential_scope="static_env_token",
            isolation="service_env",
            warnings=token_warnings,
        )

    if result.returncode != 0:
        return _provider_result(
            ok=False,
            strict=strict,
            reason="GITHUB_AUTH_UNUSABLE",
            message="GitHub CLI auth is not usable for local service PR operations.",
            detail=result.stderr or result.stdout or "gh auth status exited non-zero",
            signals=[token_signal, "gh auth status"],
            capabilities=["pr_create", "comment", "merge"],
            secrets=secrets,
            credential_sources=[token_source],
            credential_scope="static_env_token",
            isolation="service_env",
            warnings=token_warnings,
        )

    return _provider_result(
        ok=True,
        strict=strict,
        reason="GITHUB_AUTH_OK",
        message="GitHub CLI auth is usable for PR creation, comments, and merges.",
        signals=[token_signal, "gh auth status"],
        capabilities=["pr_create", "comment", "merge"],
        secrets=secrets,
        credential_sources=[token_source],
        credential_scope="static_env_token",
        isolation="service_env",
        warnings=token_warnings,
    )


def _expired_codex_access_token_at(auth_path: Path) -> datetime | None:
    """Read the local expiry claim as a readiness hint without verifying the JWT."""
    try:
        auth = json.loads(auth_path.read_text(encoding="utf-8"))
        if not isinstance(auth, dict):
            return None
        api_key = auth.get("OPENAI_API_KEY")
        if isinstance(api_key, str) and api_key:
            return None
        tokens = auth.get("tokens")
        if not isinstance(tokens, dict):
            return None
        access_token = tokens.get("access_token")
        if not isinstance(access_token, str):
            return None
        segments = access_token.split(".", maxsplit=3)
        if len(segments) != 3 or not all(segments):
            return None
        payload = segments[1]
        padded = payload + "=" * (-len(payload) % 4)
        claims = json.loads(base64.b64decode(padded, altchars=b"-_", validate=True).decode("utf-8"))
        if not isinstance(claims, dict):
            return None
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or isinstance(exp, bool):
            return None
        expiry = datetime.fromtimestamp(exp, tz=UTC)
    except (OSError, ValueError, OverflowError, RecursionError):
        # Parser errors can contain credential material. Keep the presence signal only.
        return None

    return expiry if exp <= time() else None


def _check_codex(
    *,
    environ: Mapping[str, str],
    host_home: Path,
    strict: bool,
    secrets: frozenset[str],
) -> dict[str, Any]:
    file_sources = _codex_file_sources(host_home)
    if file_sources:
        signals = [source["signal"] for source in file_sources]
        expiry = (
            _expired_codex_access_token_at(host_home / ".codex" / "auth.json")
            if "~/.codex/auth.json" in signals
            else None
        )
        reason = "CODEX_FILE_AUTH_PRESENT"
        message = "Codex auth files are visible for per-workspace isolated copies."
        action = None
        if expiry is not None:
            reason = "CODEX_FILE_AUTH_EXPIRED"
            expired_at = expiry.isoformat().replace("+00:00", "Z")
            message = f"The Codex access token in ~/.codex/auth.json expired at {expired_at}."
            action = (
                "Run `codex` once on the host, or `codex login` if that fails, "
                "to refresh ~/.codex/auth.json before dispatching."
            )
        return _provider_result(
            ok=expiry is None,
            strict=strict,
            reason=reason,
            message=message,
            action=action,
            signals=signals,
            secrets=secrets,
            credential_sources=file_sources,
            credential_scope="isolated_workspace",
            isolation="per_workspace_copy",
            warnings=[],
        )

    signal = _first_present_env(environ, _CODEX_ENV_KEYS)
    if signal is not None:
        return _provider_result(
            ok=True,
            strict=strict,
            reason="CODEX_ENV_AUTH_PRESENT",
            message="Codex auth is visible through service environment variables.",
            signals=[signal],
            secrets=secrets,
            credential_sources=[
                _credential_source(
                    type_="env",
                    signal=signal,
                    credential_scope="static_env_token",
                    isolation="service_env",
                )
            ],
            credential_scope="static_env_token",
            isolation="service_env",
            warnings=[
                _security_warning(
                    "STATIC_TOKEN_FALLBACK",
                    f"Codex auth is supplied by static service environment variable {signal}.",
                )
            ],
        )

    return _provider_result(
        ok=False,
        strict=strict,
        reason="CODEX_AUTH_MISSING",
        message=(
            "No Codex auth signal was visible. Mount ~/.codex or set OPENAI_API_KEY, "
            "OPENAI_API_TOKEN, CODEX_API_KEY, or CODEX_AUTH_TOKEN."
        ),
        secrets=secrets,
        credential_scope="not_observed",
        isolation="none",
    )


def _check_claude(
    *,
    environ: Mapping[str, str],
    host_home: Path,
    work_dir: Path,
    strict: bool,
    secrets: frozenset[str],
) -> dict[str, Any]:
    """Check whether Claude Code authentication signals are present.

    Probes file-based (``~/.claude`` directory + ``~/.claude.json``) and
    environment-based (``ANTHROPIC_API_KEY`` etc.) auth sources.  Reports
    the isolation posture (overlay vs per-workspace copy) determined by
    ``force_copy_isolation_requested`` and overlay path constraints.

    When the effective ``environ`` carries ``AWF_WORK_DIR_BIND_PROPAGATION``
    (set by bootstrap on non-propagating hosts or read from the compose
    env-file by status), the value is attached as ``mount_propagation`` so
    callers can correlate the readiness check with the bind-propagation
    posture.

    The force-copy and overlay-path-reserved-chars probes read the passed
    ``environ`` (not ``os.environ``) because bootstrap folds the operator
    override into the readiness environ dict; a default ``os.environ``
    probe would miss it and overstate overlay isolation.
    """
    # ``~/.claude`` is isolated per workspace via a shared read-only overlay base
    # + per-workspace writable upper when overlayfs is available, else a full
    # per-workspace copy. ``~/.claude.json`` is *always* a per-workspace copy
    # (the resolver never overlays it), so the overlay posture applies only to
    # the directory source — labelling the file source with the overlay label
    # would overstate its isolation/disk posture on ``.claude.json``-only hosts.
    #
    # The force-copy probe reads the *passed* ``environ``, not ``os.environ``:
    # ``awf service bootstrap`` on a non-propagating host folds
    # ``AWF_CLAUDE_AUTH_FORCE_COPY=true`` into the readiness ``environ`` dict (the
    # worker provisions with the copy fallback) rather than the CLI process
    # environment, so a default probe over ``os.environ`` would miss it and report
    # ``per_workspace_overlay`` while the worker actually uses per-workspace copies.
    #
    # The reserved-chars probe folds in the same deterministic, host-level copy
    # fallback the worker takes when ``work_dir`` (the overlay auth root, inherited
    # from ``AWF_WORK_DIR`` / ``AWF_HOST_WORK_DIR``) carries a ``,`` or ``:`` that
    # overlayfs's unescapable ``-o`` payload cannot encode. Every overlay mount
    # degrades to per-workspace copy there, so the label must report copy rather
    # than overstate overlay isolation.
    force_copy_requested = force_copy_isolation_requested(environ)
    propagation_posture = environ.get("AWF_WORK_DIR_BIND_PROPAGATION")
    file_sources: list[dict[str, str]] = []
    # ``is_dir``, not ``exists``: the resolver mounts the directory source only
    # when ``source_dir.is_dir()``, so a regular-file ``~/.claude`` is neither
    # mounted nor overlaid. Reporting it as a directory source would advertise an
    # overlay/copy posture the workspace never gets, and — because that host never
    # calls ``supported()`` — would leave the overlay-fallback warning below
    # standing forever on evidence nothing refreshes or discards.
    claude_dir_present = (host_home / ".claude").is_dir()
    # Recorded refusal evidence (``REFUSED``/``TIMEOUT``/``UMOUNT_FAILED`` on a host
    # that passed every cheap gate) means the worker's ``supported()`` returns False
    # and *every* ``~/.claude`` provision takes the full-copy fallback. It is
    # therefore an isolation signal, not just a warning: folded into the label below
    # so readiness cannot warn about a copy fallback while reporting
    # ``per_workspace_overlay``. Gating (directory source present, current
    # force-copy request wins, ``host_env=environ`` over ``os.environ``) is spelled
    # out where the warning is appended.
    overlay_unexpected = (
        claude_dir_present
        and not force_copy_requested
        and overlay_unexpectedly_unavailable(work_dir, host_env=environ)
    )
    directory_isolation = claude_auth_isolation_label(
        force_copy_requested=lambda: force_copy_requested,
        # Both inputs answer the same question — "can an overlay be mounted for
        # this ``work_dir``?" — one from the path's own characters, one from what
        # the worker's real probe recorded under it.
        overlay_path_unsupported=lambda: (
            overlay_unexpected or overlay_path_has_reserved_chars(work_dir)
        ),
    )
    if claude_dir_present:
        file_sources.append(
            _credential_source(
                type_="path",
                signal="~/.claude",
                credential_scope="isolated_workspace",
                isolation=directory_isolation,
            )
        )
    if (host_home / ".claude.json").exists():
        file_sources.append(
            _credential_source(
                type_="path",
                signal="~/.claude.json",
                credential_scope="isolated_workspace",
                isolation="per_workspace_copy",
            )
        )
    if file_sources:
        # The worker records overlay-probe evidence under ``<work_dir>/auth/_shared``
        # when — and only when — every cheap gate passed and it still could not
        # mount (#874, an LSM denying mount(2)). A host that legitimately cannot
        # overlay (hosted/GKE, force-copy, no CAP_SYS_ADMIN) never probes, so no
        # evidence exists and this stays silent. Visibility only: ``ok``,
        # ``status`` and ``severity`` are deliberately unchanged, because the
        # per-workspace copy fallback remains a fully supported posture and must
        # never gate readiness.
        # A host currently requesting force-copy fails the first cheap gate, so it
        # does not probe: evidence still on disk was written under an earlier
        # posture and warning about it would fault the intended copy fallback.
        # The same applies to a host carrying only ``~/.claude.json``: the resolver
        # never overlays that file (it is always copied) and, without the
        # ``~/.claude`` directory, never calls ``supported()`` — so nothing
        # refreshes or discards evidence left by an earlier posture, and warning
        # would report a standing overlay fallback for a source that never
        # overlays. Gate on the directory source, not on any file source.
        #
        # ``host_env=environ`` for the same reason ``force_copy_requested`` above
        # reads the passed mapping: the predicate defaults to ``os.environ``, so a
        # stale truthy ``AWF_CLAUDE_AUTH_FORCE_COPY`` in the CLI process would
        # suppress valid refusal evidence even when the effective posture is
        # overlay.
        overlay_warnings: list[dict[str, str]] = []
        if overlay_unexpected:
            overlay_warnings.append(
                _security_warning(
                    "CLAUDE_AUTH_OVERLAY_UNEXPECTEDLY_UNAVAILABLE",
                    (
                        "The per-workspace ~/.claude overlay could not be mounted on a host "
                        "that supports it; provisioning falls back to a full per-workspace "
                        "copy. See <work_dir>/auth/_shared/overlay-probe.json."
                    ),
                )
            )
        result = _provider_result(
            ok=True,
            strict=strict,
            reason="CLAUDE_FILE_AUTH_PRESENT",
            message="Claude Code auth files are visible to the local service.",
            signals=[source["signal"] for source in file_sources],
            secrets=secrets,
            credential_sources=file_sources,
            credential_scope="isolated_workspace",
            isolation=file_sources[0]["isolation"],
            warnings=overlay_warnings,
        )
        if overlay_warnings:
            # Flat string, not a nested mapping: doctor's ``_metadata_from_mapping``
            # + ``_redact_mapping`` is what renders provider metadata, and only a
            # flat scalar survives it intact.
            result["claude_auth_overlay"] = "unexpectedly_unavailable"
    elif (signal := _first_present_env(environ, _CLAUDE_ENV_KEYS)) is not None:
        result = _provider_result(
            ok=True,
            strict=strict,
            reason="CLAUDE_ENV_AUTH_PRESENT",
            message="Claude Code auth is visible through service environment variables.",
            signals=[signal],
            secrets=secrets,
            credential_sources=[
                _credential_source(
                    type_="env",
                    signal=signal,
                    credential_scope="static_env_token",
                    isolation="service_env",
                )
            ],
            credential_scope="static_env_token",
            isolation="service_env",
            warnings=[
                _security_warning(
                    "STATIC_TOKEN_FALLBACK",
                    f"Claude Code auth is supplied by static service environment variable {signal}.",
                )
            ],
        )
    else:
        result = _provider_result(
            ok=False,
            strict=strict,
            reason="CLAUDE_AUTH_MISSING",
            message=(
                "No Claude Code auth signal was visible. Set ANTHROPIC_API_KEY, "
                "ANTHROPIC_AUTH_TOKEN, CLAUDE_CODE_OAUTH_TOKEN, or mount ~/.claude."
            ),
            secrets=secrets,
            credential_scope="not_observed",
            isolation="none",
        )
    if propagation_posture is not None:
        result["mount_propagation"] = propagation_posture
    return result


def _check_cursor(
    *,
    environ: Mapping[str, str],
    strict: bool,
    secrets: frozenset[str],
) -> dict[str, Any]:
    """Check whether Cursor API-key auth is visible to the service."""
    signal = _first_present_env(environ, _CURSOR_ENV_KEYS)
    if signal is not None:
        return _provider_result(
            ok=True,
            strict=strict,
            reason="CURSOR_ENV_AUTH_PRESENT",
            message="Cursor auth is visible through service environment variables.",
            signals=[signal],
            secrets=secrets,
            credential_sources=[
                _credential_source(
                    type_="env",
                    signal=signal,
                    credential_scope="static_env_token",
                    isolation="service_env",
                )
            ],
            credential_scope="static_env_token",
            isolation="service_env",
            warnings=[
                _security_warning(
                    "STATIC_TOKEN_FALLBACK",
                    f"Cursor auth is supplied by static service environment variable {signal}.",
                )
            ],
        )

    return _provider_result(
        ok=False,
        strict=strict,
        reason="CURSOR_AUTH_MISSING",
        message="No Cursor auth signal was visible. Set CURSOR_API_KEY.",
        secrets=secrets,
        credential_scope="not_observed",
        isolation="none",
    )


def _check_cursor_readiness(
    settings: ServiceSettings,
    *,
    environ: Mapping[str, str],
    strict: bool,
    run_subprocess: SubprocessRun,
    secrets: frozenset[str],
) -> dict[str, Any]:
    """Combine Cursor env auth with the runtime CLI availability probe."""
    cursor_result = _check_cursor(environ=environ, strict=strict, secrets=secrets)
    if cursor_result.get("ok") is not True:
        return cursor_result

    probe = _probe_agent_runtime_cli(
        settings,
        executable="cursor-agent",
        provider="cursor",
        environ=environ,
        run_subprocess=run_subprocess,
        secrets=secrets,
    )
    runtime_cli_probe = _runtime_cli_probe_payload(probe)
    if probe.get("status") == "ok":
        cursor_result["runtime_cli_probe"] = runtime_cli_probe
        return cursor_result

    reason = str(probe.get("reason_code") or "CURSOR_RUNTIME_CLI_NOT_FOUND")
    message = str(probe.get("message") or "Cursor auth was found but cursor-agent is unavailable.")
    result = _provider_result(
        ok=False,
        strict=strict,
        reason=reason,
        message=message,
        detail=str(probe.get("detail") or "") or None,
        signals=[
            *[signal for signal in cursor_result.get("signals", []) if isinstance(signal, str)],
            "cursor-agent",
        ],
        secrets=secrets,
        credential_sources=_credential_sources(cursor_result),
        credential_scope=str(cursor_result.get("credential_scope") or "static_env_token"),
        isolation=str(cursor_result.get("isolation") or "service_env"),
        warnings=[
            *[
                warning
                for warning in cursor_result.get("warnings", [])
                if isinstance(warning, Mapping)
            ],
            _security_warning(
                reason,
                _redact(message, secrets),
                severity="error" if strict else "warning",
            ),
        ],
    )
    result["runtime_cli_probe"] = runtime_cli_probe
    return result


def _check_antigravity(
    *,
    environ: Mapping[str, str],
    strict: bool,
    secrets: frozenset[str],
) -> dict[str, Any]:
    """Check whether Antigravity API-key auth is visible to the service."""
    signal = _first_present_env(environ, ("GEMINI_API_KEY",))
    if signal is not None:
        return _provider_result(
            ok=True,
            strict=strict,
            reason="ANTIGRAVITY_ENV_AUTH_PRESENT",
            message="Antigravity auth is visible through service environment variables.",
            signals=[signal],
            secrets=secrets,
            credential_sources=[
                _credential_source(
                    type_="env",
                    signal=signal,
                    credential_scope="static_env_token",
                    isolation="service_env",
                )
            ],
            credential_scope="static_env_token",
            isolation="service_env",
            warnings=[
                _security_warning(
                    "STATIC_TOKEN_FALLBACK",
                    f"Antigravity auth is supplied by static service environment variable {signal}.",
                )
            ],
        )

    return _provider_result(
        ok=False,
        strict=strict,
        reason="ANTIGRAVITY_AUTH_MISSING",
        message="No Antigravity auth signal was visible. Set GEMINI_API_KEY.",
        secrets=secrets,
        credential_scope="not_observed",
        isolation="none",
    )


def _check_antigravity_readiness(
    settings: ServiceSettings,
    *,
    environ: Mapping[str, str],
    strict: bool,
    run_subprocess: SubprocessRun,
    secrets: frozenset[str],
) -> dict[str, Any]:
    """Combine Antigravity env auth with the runtime CLI availability probe."""
    antigravity_result = _check_antigravity(environ=environ, strict=strict, secrets=secrets)
    if antigravity_result.get("ok") is not True:
        return antigravity_result

    probe = _probe_agent_runtime_cli(
        settings,
        executable="agy",
        provider="antigravity",
        environ=environ,
        run_subprocess=run_subprocess,
        secrets=secrets,
    )
    runtime_cli_probe = _runtime_cli_probe_payload(probe)
    if probe.get("status") == "ok":
        antigravity_result["runtime_cli_probe"] = runtime_cli_probe
        return antigravity_result

    reason = str(probe.get("reason_code") or "ANTIGRAVITY_RUNTIME_CLI_NOT_FOUND")
    message = str(probe.get("message") or "Antigravity auth was found but agy is unavailable.")
    result = _provider_result(
        ok=False,
        strict=strict,
        reason=reason,
        message=message,
        detail=str(probe.get("detail") or "") or None,
        signals=[
            *[
                signal
                for signal in antigravity_result.get("signals", [])
                if isinstance(signal, str)
            ],
            "agy",
        ],
        secrets=secrets,
        credential_sources=_credential_sources(antigravity_result),
        credential_scope=str(antigravity_result.get("credential_scope") or "static_env_token"),
        isolation=str(antigravity_result.get("isolation") or "service_env"),
        warnings=[
            *[
                warning
                for warning in antigravity_result.get("warnings", [])
                if isinstance(warning, Mapping)
            ],
            _security_warning(
                reason,
                _redact(message, secrets),
                severity="error" if strict else "warning",
            ),
        ],
    )
    result["runtime_cli_probe"] = runtime_cli_probe
    return result


# Imported at module end to mirror the established mutual-import ordering: the
# referenced constants, credential helpers, and redaction helpers are all bound on
# the ``provider_readiness`` module (its own top-level constants plus the helper /
# redaction names it re-exports at its own module end) before this leaf is pulled
# in, and these helpers reference them only at call time, so the late binding is
# safe.
from awf.service.provider_readiness import (  # noqa: E402
    _CLAUDE_ENV_KEYS,
    _CODEX_ENV_KEYS,
    _CURSOR_ENV_KEYS,
    _GITHUB_TIMEOUT_SECONDS,
    SubprocessRun,
    _credential_sources,
)
from awf.service.provider_readiness_helpers import (  # noqa: E402
    _codex_file_sources,
    _credential_source,
    _first_present_env,
    _github_token,
    _probe_agent_runtime_cli,
    _provider_result,
    _runtime_cli_probe_payload,
    _security_warning,
)
from awf.service.provider_readiness_redaction import (  # noqa: E402
    _log_redacted_exception,
    _redact,
)
