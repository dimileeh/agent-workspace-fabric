"""Guard the PR monitor dependency chain and entry points against import cycles."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.unit
@pytest.mark.parametrize(
    "module",
    [
        "awf.common.forge",
        "awf.common.github_client",
        "awf.common.github_client_parsing",
        "awf.common.github_client_threads",
        "awf.common.git_auth",
        "awf.node.git_manager",
        "awf.profiles.resolver",
        "awf.runtime.pr_monitor",
        "awf.service.gitconfig_source",
        "awf.runtime.release_pr_monitor",
        "awf.profiles",
        "awf.profiles.models",
        "awf.api.app",
        "awf.control.worker",
        "awf.cli",
        # Additional targets from local Compose and project scripts.
        "awf.cli.main",
        "awf.service.worker",
        "alembic.config",
        # The agent runtime Dockerfile's diagnostic wrapper.
        "awf.runtime.provider_diagnostic_fixture",
    ],
)
def test_import_in_fresh_interpreter(module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-c", f"import {module}"],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )

    assert result.returncode == 0, f"Import of {module} failed:\n{result.stderr}"
