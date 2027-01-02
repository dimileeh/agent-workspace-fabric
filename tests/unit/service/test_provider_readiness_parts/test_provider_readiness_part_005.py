"""Codex provider credential readiness checks for local service mode."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
import structlog

from awf.service import provider_readiness_provider_checks
from awf.service.provider_readiness import (
    collect_agent_readiness,
    selected_provider_readiness_preflight,
)

from .test_provider_readiness_part_001 import (
    _settings,
    _unexpected_subprocess,
)

_NOW = 1_800_000_000
_FAKE_SIGNATURE = "fake-codex-jwt-signature"
_FAKE_SUBJECT = "fake-codex-jwt-subject"
_FAKE_REFRESH_TOKEN = "fake-codex-refresh-token"
_FAKE_API_KEY = "fake-codex-file-api-key"


def _jwt_segment(value: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


_FAKE_HEADER = _jwt_segment({"alg": "HS256", "kid": "fake-codex-jwt-header"})


def _jwt(payload: str) -> str:
    return f"{_FAKE_HEADER}.{payload}.{_FAKE_SIGNATURE}"


def _access_token(exp: object) -> str:
    return _jwt(_jwt_segment({"exp": exp, "sub": _FAKE_SUBJECT}))


def _auth_json(token: object, *, api_key: str | None = None) -> bytes:
    return json.dumps(
        {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": api_key,
            "tokens": {"access_token": token, "refresh_token": _FAKE_REFRESH_TOKEN},
        }
    ).encode()


@pytest.fixture
def codex_auth_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home" / ".codex" / "auth.json"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(provider_readiness_provider_checks, "time", lambda: _NOW)
    return path


def _assert_no_auth_material(value: object, *extra_secrets: str) -> None:
    serialized = json.dumps(value, sort_keys=True)
    for secret in (
        _FAKE_HEADER,
        "fake-codex-jwt-header",
        _FAKE_SIGNATURE,
        _FAKE_SUBJECT,
        _FAKE_REFRESH_TOKEN,
        _FAKE_API_KEY,
        *extra_secrets,
    ):
        assert secret not in serialized


def _unexpected_http(url: str, **_kwargs: object) -> Any:
    pytest.fail(f"unexpected HTTP probe: {url}")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("strict", "exp", "api_key", "status", "expiry_utc"),
    [
        (True, _NOW - 60, None, "fail", "2027-01-15T07:59:00Z"),
        (False, _NOW - 60, "", "warn", "2027-01-15T07:59:00Z"),
        (True, _NOW, None, "fail", "2027-01-15T08:00:00Z"),
    ],
)
def test_provider_readiness_codex_file_auth_expired(
    tmp_path: Path,
    codex_auth_path: Path,
    strict: bool,
    exp: int,
    api_key: str | None,
    status: str,
    expiry_utc: str,
) -> None:
    codex_auth_path.write_bytes(_auth_json(_access_token(_NOW + 60)))
    present = collect_agent_readiness(
        _settings(tmp_path), environ={}, run_subprocess=_unexpected_subprocess
    )["providers"]["codex"]

    token = _access_token(exp)
    codex_auth_path.write_bytes(_auth_json(token, api_key=api_key))
    payload = collect_agent_readiness(
        _settings(tmp_path),
        environ={},
        strict_providers={"codex"} if strict else set(),
        run_subprocess=_unexpected_subprocess,
    )

    codex = payload["providers"]["codex"]
    assert codex["ok"] is False
    assert codex["status"] == status
    assert codex["reason"] == "CODEX_FILE_AUTH_EXPIRED"
    assert expiry_utc in codex["message"]
    assert "`codex` once on the host" in codex["action"]
    assert "`codex login`" in codex["action"]
    for field in ("signals", "credential_sources", "credential_scope", "isolation"):
        assert codex[field] == present[field]
    _assert_no_auth_material(payload, token.split(".")[1])


@pytest.mark.unit
@pytest.mark.parametrize(
    ("exp", "api_key"),
    [(_NOW + 60, None), (_NOW + 0.5, None), (_NOW - 60, _FAKE_API_KEY)],
    ids=["future-integer", "future-fraction", "file-api-key"],
)
def test_provider_readiness_codex_file_auth_without_expiry_failure(
    tmp_path: Path,
    codex_auth_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exp: int | float,
    api_key: str | None,
) -> None:
    token = _access_token(exp)
    codex_auth_path.write_bytes(_auth_json(token, api_key=api_key))
    reads = []
    read_text = Path.read_text

    def count_reads(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == codex_auth_path:
            reads.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", count_reads)
    payload = collect_agent_readiness(
        _settings(tmp_path), environ={}, run_subprocess=_unexpected_subprocess
    )

    assert reads == [codex_auth_path]
    codex = payload["providers"]["codex"]
    assert codex["ok"] is True
    assert codex["status"] == "ok"
    assert codex["reason"] == "CODEX_FILE_AUTH_PRESENT"
    _assert_no_auth_material(payload, token.split(".")[1])


@pytest.mark.unit
@pytest.mark.parametrize(
    "auth_json",
    [
        pytest.param(None, id="missing-auth-file"),
        pytest.param(b"\xfffake-codex-refresh-token", id="invalid-utf8"),
        pytest.param(b'{"access_token":"fake-codex-refresh-token"', id="malformed-auth-json"),
        pytest.param(b"[" * 2000 + b"]" * 2000, id="over-nested-auth-json"),
        pytest.param(b'["fake-codex-refresh-token"]', id="non-object-auth-json"),
        pytest.param(b"{}", id="missing-tokens"),
        pytest.param(b'{"tokens":[]}', id="non-object-tokens"),
        pytest.param(b'{"tokens":{}}', id="missing-access-token"),
        pytest.param(_auth_json(42), id="non-string-access-token"),
        pytest.param(_auth_json(_FAKE_SIGNATURE), id="malformed-jwt"),
        pytest.param(_auth_json(_jwt("")), id="empty-jwt-segment"),
        pytest.param(_auth_json(_jwt(_jwt_segment({"exp": 0}) + "!")), id="invalid-base64"),
        pytest.param(_auth_json(_jwt("a")), id="invalid-base64-length"),
        pytest.param(_auth_json(_jwt("_w")), id="invalid-jwt-utf8"),
        pytest.param(_auth_json(_jwt("ew")), id="invalid-jwt-json"),
        pytest.param(_auth_json(_jwt(_jwt_segment([_FAKE_SUBJECT]))), id="non-object-payload"),
        pytest.param(_auth_json(_jwt(_jwt_segment({"sub": _FAKE_SUBJECT}))), id="missing-exp"),
        pytest.param(_auth_json(_access_token("0")), id="string-exp"),
        pytest.param(_auth_json(_access_token(False)), id="boolean-exp"),
        pytest.param(_auth_json(_access_token(float("nan"))), id="nan-exp"),
        pytest.param(_auth_json(_access_token(float("-inf"))), id="infinite-exp"),
        pytest.param(_auth_json(_access_token(10**400)), id="unrepresentable-exp"),
    ],
)
def test_provider_readiness_codex_file_auth_indeterminate_expiry(
    tmp_path: Path,
    codex_auth_path: Path,
    auth_json: bytes | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if auth_json is not None:
        codex_auth_path.write_bytes(auth_json)

    with structlog.testing.capture_logs() as logs:
        payload = collect_agent_readiness(
            _settings(tmp_path), environ={}, run_subprocess=_unexpected_subprocess
        )

    codex = payload["providers"]["codex"]
    assert codex["ok"] is True
    assert codex["status"] == "ok"
    assert codex["reason"] == "CODEX_FILE_AUTH_PRESENT"
    _assert_no_auth_material([payload, logs, caplog.text])


@pytest.mark.unit
def test_provider_readiness_codex_file_auth_unreadable_expiry_falls_back(
    tmp_path: Path,
    codex_auth_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = _access_token(0)
    codex_auth_path.write_bytes(_auth_json(token))
    read_text = Path.read_text

    def deny_auth_read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == codex_auth_path:
            raise PermissionError(_FAKE_REFRESH_TOKEN)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny_auth_read)
    with structlog.testing.capture_logs() as logs:
        payload = collect_agent_readiness(
            _settings(tmp_path), environ={}, run_subprocess=_unexpected_subprocess
        )

    assert payload["providers"]["codex"]["reason"] == "CODEX_FILE_AUTH_PRESENT"
    _assert_no_auth_material([payload, logs, caplog.text], token.split(".")[1])


@pytest.mark.unit
def test_selected_provider_preflight_blocks_expired_codex_file_auth(
    tmp_path: Path, codex_auth_path: Path
) -> None:
    token = _access_token(0)
    codex_auth_path.write_bytes(_auth_json(token))

    result = selected_provider_readiness_preflight(
        _settings(tmp_path),
        agent="codex",
        task_policy={},
        environ={},
        run_subprocess=_unexpected_subprocess,
        http_get=_unexpected_http,
    )

    assert result["auth_status"] == "fail"
    assert result["readiness_status"] == "blocked"
    assert result["blocks_launch"] is True
    assert result["probe_status"] == "skipped"
    assert result["reason_code"] == "CODEX_FILE_AUTH_EXPIRED"
    assert "1970-01-01T00:00:00Z" in result["message"]
    _assert_no_auth_material(result, token.split(".")[1])


@pytest.mark.unit
def test_provider_readiness_codex_isolated_file_auth_reports_least_privilege(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True)
    (codex_home / "auth.json").write_text('{"token":"codex_file_secret"}')
    (codex_home / "config.toml").write_text("model = 'gpt-5.5'\n")
    (codex_home / "installation_id").write_text("installation-secret\n")
    (codex_home / "sessions").mkdir()
    (codex_home / "sessions" / "session.jsonl").write_text("session-secret\n")
    (codex_home / "logs_2.db").write_text("log-secret\n")

    payload = collect_agent_readiness(
        _settings(tmp_path),
        environ={},
        run_subprocess=_unexpected_subprocess,
    )

    codex = payload["providers"]["codex"]
    assert codex["ok"] is True
    assert codex["status"] == "ok"
    assert codex["reason"] == "CODEX_FILE_AUTH_PRESENT"
    assert codex["credential_scope"] == "isolated_workspace"
    assert codex["isolation"] == "per_workspace_copy"
    assert codex["warnings"] == []
    assert {source["signal"] for source in codex["credential_sources"]} >= {
        "~/.codex/auth.json",
        "~/.codex/config.toml",
        "~/.codex/installation_id",
    }
    serialized = json.dumps(payload, sort_keys=True)
    for secret in (
        "codex_file_secret",
        "installation-secret",
        "session-secret",
        "log-secret",
    ):
        assert secret not in serialized


@pytest.mark.unit
def test_provider_readiness_codex_rules_directory_is_reported(tmp_path: Path) -> None:
    codex_home = tmp_path / "home" / ".codex"
    (codex_home / "rules").mkdir(parents=True)

    payload = collect_agent_readiness(
        _settings(tmp_path),
        environ={},
        run_subprocess=_unexpected_subprocess,
    )

    codex = payload["providers"]["codex"]
    assert codex["reason"] == "CODEX_FILE_AUTH_PRESENT"
    assert "~/.codex/rules" in {source["signal"] for source in codex["credential_sources"]}


@pytest.mark.unit
def test_provider_readiness_codex_empty_directory_is_reported(tmp_path: Path) -> None:
    (tmp_path / "home" / ".codex").mkdir(parents=True)

    payload = collect_agent_readiness(
        _settings(tmp_path),
        environ={},
        run_subprocess=_unexpected_subprocess,
    )

    codex = payload["providers"]["codex"]
    assert codex["reason"] == "CODEX_FILE_AUTH_PRESENT"
    assert codex["credential_sources"] == [
        {
            "type": "path",
            "signal": "~/.codex",
            "credential_scope": "isolated_workspace",
            "isolation": "per_workspace_copy",
        }
    ]


@pytest.mark.unit
def test_provider_readiness_codex_static_env_auth_warns_without_leaking_value(
    tmp_path: Path,
) -> None:
    token = "sk-proj-codex-env-secret"

    payload = collect_agent_readiness(
        _settings(tmp_path),
        environ={"OPENAI_API_KEY": token},
        run_subprocess=_unexpected_subprocess,
    )

    codex = payload["providers"]["codex"]
    assert codex["ok"] is True
    assert codex["status"] == "ok"
    assert codex["reason"] == "CODEX_ENV_AUTH_PRESENT"
    assert codex["credential_scope"] == "static_env_token"
    assert codex["isolation"] == "service_env"
    assert codex["credential_sources"] == [
        {
            "type": "env",
            "signal": "OPENAI_API_KEY",
            "credential_scope": "static_env_token",
            "isolation": "service_env",
        }
    ]
    assert {warning["reason"] for warning in codex["warnings"]} == {"STATIC_TOKEN_FALLBACK"}
    serialized = json.dumps(payload, sort_keys=True)
    assert token not in serialized
    assert "OPENAI_API_KEY" in serialized


@pytest.mark.unit
def test_provider_readiness_codex_missing_warns_by_default_and_fails_when_strict(
    tmp_path: Path,
) -> None:
    default_payload = collect_agent_readiness(
        _settings(tmp_path),
        environ={},
        run_subprocess=_unexpected_subprocess,
    )

    default_codex = default_payload["providers"]["codex"]
    assert default_payload["status"] == "ok"
    assert default_codex["ok"] is False
    assert default_codex["status"] == "warn"
    assert default_codex["reason"] == "CODEX_AUTH_MISSING"
    assert default_codex["credential_scope"] == "not_observed"
    assert default_codex["isolation"] == "none"

    strict_payload = collect_agent_readiness(
        _settings(tmp_path),
        environ={},
        strict_providers={"codex"},
        run_subprocess=_unexpected_subprocess,
    )

    strict_codex = strict_payload["providers"]["codex"]
    assert strict_payload["status"] == "fail"
    assert strict_payload["strict_providers"] == ["codex"]
    assert strict_codex["status"] == "fail"
    assert strict_codex["reason"] == "CODEX_AUTH_MISSING"
