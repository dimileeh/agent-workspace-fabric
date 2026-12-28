"""PR monitor adoption: Codex host file-auth expiry gate."""

from __future__ import annotations

import base64
import json
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from awf.api.schemas import PullRequestMonitorAdoptionRequest
from awf.common.config import Settings
from awf.db.enums import AgentRuntime
from awf.db.models import Operation, Task, TaskAttempt, Workspace, WorkspaceEvent
from awf.db.repositories import WorkspaceRepository
from awf.db.session import make_session_factory
from awf.service import workspaces_create
from awf.service.pr_monitor_adoption import (
    PRMonitorAdoptionError,
    PullRequestMonitorAdoptionService,
)
from awf.service.pr_monitor_adoption_codex_preflight import (
    _raise_if_codex_file_auth_expired,
)
from awf.service.provider_readiness import _CODEX_ENV_KEYS
from tests.postgres import postgres_test_engine

from .test_pr_monitor_adoption_part_001 import _metadata, _MetadataFetcher

_FAKE_SIGNATURE = "fake-adoption-codex-jwt-signature"
_FAKE_SUBJECT = "fake-adoption-codex-jwt-subject"
_FAKE_REFRESH_TOKEN = "fake-adoption-codex-refresh-token"


@pytest.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with postgres_test_engine() as engine:
        yield make_session_factory(engine)


@pytest.fixture(autouse=True)
def _no_codex_env_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _CODEX_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _jwt_segment(value: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


def _access_token(exp: int) -> str:
    header = _jwt_segment({"alg": "HS256", "typ": "JWT"})
    payload = _jwt_segment({"exp": exp, "sub": _FAKE_SUBJECT})
    return f"{header}.{payload}.{_FAKE_SIGNATURE}"


def _write_codex_auth(home: Path, *, expired: bool) -> str:
    exp = 1 if expired else int(time.time()) + 3600
    token = _access_token(exp)
    path = home / ".codex" / "auth.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "OPENAI_API_KEY": None,
                "tokens": {"access_token": token, "refresh_token": _FAKE_REFRESH_TOKEN},
            }
        )
    )
    return token


def _assert_no_auth_material(value: object, token: str) -> None:
    serialized = json.dumps(value, sort_keys=True, default=str)
    for secret in (token, token.split(".")[1], _FAKE_SIGNATURE, _FAKE_REFRESH_TOKEN):
        assert secret not in serialized


def _settings(home: Path) -> Settings:
    return Settings(_env_file=None, host_home=str(home))


def _request(**overrides: Any) -> PullRequestMonitorAdoptionRequest:
    return PullRequestMonitorAdoptionRequest(
        repo_slug="dimileeh/aira-web",
        pr_number=277,
        **overrides,
    )


async def _count(session: AsyncSession, model: type[Any]) -> int:
    return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


def _forbid_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*_args: object, **_kwargs: object) -> None:
        pytest.fail("adoption must not spawn a provider readiness subprocess")

    monkeypatch.setattr(subprocess, "run", _fail)


def _spy_preflight(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []
    original = workspaces_create._selected_provider_preflight_for_task_async

    async def _spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs.get("agent"))
        return await original(*args, **kwargs)

    monkeypatch.setattr(workspaces_create, "_selected_provider_preflight_for_task_async", _spy)
    return calls


class TestCodexFileAuthExpiryAdoptionGate:
    @pytest.mark.unit
    async def test_codex_expired_token_refuses_adoption_without_rows(
        self,
        factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        home = tmp_path / "home"
        token = _write_codex_auth(home, expired=True)
        fetcher = _MetadataFetcher(_metadata())

        async with factory() as session:
            service = PullRequestMonitorAdoptionService(
                session,
                metadata_fetcher=fetcher,
                settings=_settings(home),
            )
            with pytest.raises(PRMonitorAdoptionError) as exc_info:
                await service.adopt(_request())
            for model in (Workspace, Task, TaskAttempt, Operation, WorkspaceEvent):
                assert await _count(session, model) == 0
            await session.rollback()

        error = exc_info.value
        assert error.error_code == "PROVIDER_READINESS_PRECHECK_FAILED"
        assert error.status_code == 503
        preflight = error.detail["provider_readiness_preflight"]
        assert preflight["reason_code"] == "CODEX_FILE_AUTH_EXPIRED"
        assert preflight["blocks_launch"] is True
        assert "expired" in error.message
        assert "`codex` once on the host" in error.message
        assert "`codex login`" in error.message
        _assert_no_auth_material({"message": error.message, "detail": error.detail}, token)
        assert fetcher.calls == []
        async with factory() as session:
            for model in (Workspace, Task, TaskAttempt, Operation, WorkspaceEvent):
                assert await _count(session, model) == 0

    @pytest.mark.unit
    async def test_codex_valid_token_adopts_without_probe_or_snapshot(
        self,
        factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = tmp_path / "home"
        _write_codex_auth(home, expired=False)
        _forbid_subprocess(monkeypatch)
        calls = _spy_preflight(monkeypatch)

        async with factory() as session:
            service = PullRequestMonitorAdoptionService(
                session,
                metadata_fetcher=_MetadataFetcher(_metadata()),
                settings=_settings(home),
            )
            response = await service.adopt(_request())
            await session.commit()

        assert response.attached_existing is False
        assert calls == [AgentRuntime.codex]
        async with factory() as session:
            workspace = await WorkspaceRepository(session).get(response.workspace_id)
            assert workspace is not None
            assert "provider_readiness_preflight" not in workspace.task_policy

    @pytest.mark.unit
    async def test_codex_missing_auth_file_adopts_as_before(
        self,
        factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        _forbid_subprocess(monkeypatch)

        async with factory() as session:
            service = PullRequestMonitorAdoptionService(
                session,
                metadata_fetcher=_MetadataFetcher(_metadata()),
                settings=_settings(home),
            )
            response = await service.adopt(_request())
            await session.commit()

        assert response.attached_existing is False
        async with factory() as session:
            workspace = await WorkspaceRepository(session).get(response.workspace_id)
            assert workspace is not None
            assert "provider_readiness_preflight" not in workspace.task_policy

    @pytest.mark.unit
    async def test_claude_code_adoption_ignores_expired_codex_token(
        self,
        factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = tmp_path / "home"
        _write_codex_auth(home, expired=True)
        calls = _spy_preflight(monkeypatch)

        async with factory() as session:
            service = PullRequestMonitorAdoptionService(
                session,
                metadata_fetcher=_MetadataFetcher(_metadata()),
                settings=_settings(home),
            )
            response = await service.adopt(_request(agent=AgentRuntime.claude_code))
            await session.commit()

        assert response.attached_existing is False
        assert calls == []
        async with factory() as session:
            workspace = await WorkspaceRepository(session).get(response.workspace_id)
            assert workspace is not None
            assert "provider_readiness_preflight" not in workspace.task_policy

    @pytest.mark.unit
    async def test_replay_attaches_existing_adoption_after_token_expires(
        self,
        factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = tmp_path / "home"
        _write_codex_auth(home, expired=False)
        _forbid_subprocess(monkeypatch)
        settings = _settings(home)

        async with factory() as session:
            first = await PullRequestMonitorAdoptionService(
                session,
                metadata_fetcher=_MetadataFetcher(_metadata()),
                settings=settings,
            ).adopt(_request())
            await session.commit()

        _write_codex_auth(home, expired=True)
        async with factory() as session:
            second = await PullRequestMonitorAdoptionService(
                session,
                metadata_fetcher=_MetadataFetcher(_metadata()),
                settings=settings,
            ).adopt(_request())
            await session.commit()

        assert second.attached_existing is True
        assert second.workspace_id == first.workspace_id
        async with factory() as session:
            assert await _count(session, Workspace) == 1

    @pytest.mark.unit
    async def test_hosted_execution_adoption_skips_codex_expiry_check(
        self,
        factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = tmp_path / "home"
        _write_codex_auth(home, expired=True)
        calls = _spy_preflight(monkeypatch)
        settings = Settings(
            _env_file=None,
            host_home=str(home),
            hosted_delegation_base_url="https://hosted.example.test",
            hosted_delegation_bearer_token="hosted-token",
        )

        async with factory() as session:
            response = await PullRequestMonitorAdoptionService(
                session,
                metadata_fetcher=_MetadataFetcher(_metadata()),
                settings=settings,
            ).adopt(_request(execution={"mode": "hosted"}))
            await session.commit()

        assert response.attached_existing is False
        assert calls == []

    @pytest.mark.unit
    async def test_hosted_node_adoption_skips_codex_expiry_check(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = tmp_path / "home"
        _write_codex_auth(home, expired=True)
        calls = _spy_preflight(monkeypatch)
        # The hosted-node path supplies agent credentials from hosted materials,
        # never the local host Codex file; the gate only reads ``request.hosted``.
        request = _request().model_copy(update={"hosted": object()})

        await _raise_if_codex_file_auth_expired(_settings(home), request)

        assert calls == []
