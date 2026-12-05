"""Release workflow tests for manifest and checksum artifact publication."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PUBLISH_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "publish.yml"


def _action_name(uses_ref: str) -> str:
    """Extract the action name from a ``uses:`` reference, stripping the ``@ref`` suffix."""
    return uses_ref.split("@", 1)[0]


def _publish_workflow() -> dict[str, Any]:
    """Load the publish workflow YAML as a mapping."""
    loaded = yaml.safe_load(PUBLISH_WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _job(workflow: dict[str, Any], name: str) -> dict[str, Any]:
    """Return a named workflow job mapping."""
    jobs = workflow.get("jobs", {})
    assert isinstance(jobs, dict)
    job = jobs.get(name)
    assert isinstance(job, dict)
    return job


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Return mapping steps from a workflow job."""
    steps = job.get("steps", [])
    assert isinstance(steps, list)
    return [step for step in steps if isinstance(step, dict)]


def _run_steps(job: dict[str, Any]) -> str:
    """Concatenate shell command bodies from workflow steps."""
    return "\n".join(str(step.get("run", "")) for step in _steps(job))


def _step_named(job: dict[str, Any], name: str) -> dict[str, Any]:
    """Return a workflow step by display name."""
    for step in _steps(job):
        if step.get("name") == name:
            return step
    raise AssertionError(f"missing workflow step named {name!r}")


def _uploaded_paths(job: dict[str, Any]) -> set[str]:
    """Collect artifact upload paths declared by a workflow job."""
    paths: set[str] = set()
    for step in _steps(job):
        if _action_name(str(step.get("uses", ""))) != "actions/upload-artifact":
            continue
        with_config = step.get("with", {})
        assert isinstance(with_config, dict)
        raw_path = with_config.get("path")
        if isinstance(raw_path, str):
            paths.update(line.strip() for line in raw_path.splitlines() if line.strip())
        elif isinstance(raw_path, list):
            paths.update(str(line).strip() for line in raw_path if str(line).strip())
    return paths


@pytest.mark.unit
@pytest.mark.parametrize(
    ("action", "ref"),
    [
        ("actions/checkout", "v7"),
        ("astral-sh/setup-uv", "v10"),
        ("actions/upload-artifact", "v7"),
        ("actions/download-artifact", "v8"),
        ("pypa/gh-action-pypi-publish", "release/v1"),
    ],
)
def test_publish_workflow_actions_pinned_to_sha_with_version_comment(action: str, ref: str) -> None:
    """Every ``uses:`` ref is pinned to a 40-char SHA with the Dependabot ``# <ref>`` comment."""
    text = PUBLISH_WORKFLOW_PATH.read_text(encoding="utf-8")

    # No floating-tag refs remain for this action.
    assert not re.search(rf"{re.escape(action)}@{re.escape(ref)}(?=\s|$)", text), action
    # Every ``uses:`` occurrence is pinned to a 40-char SHA with the version comment, so a
    # single mis-pinned duplicate cannot hide behind a correctly pinned sibling.
    uses_lines = re.findall(rf"^\s*(?:-\s*)?uses:\s*{re.escape(action)}@\S+.*", text, re.MULTILINE)
    assert uses_lines, f"No occurrences of {action} found"
    for line in uses_lines:
        assert re.search(
            rf"uses:\s*{re.escape(action)}@[0-9a-f]{{40}}\s+# {re.escape(ref)}\b", line
        ), f"Action {action} in line '{line}' is not pinned to a 40-char SHA with comment '# {ref}'"


@pytest.mark.unit
def test_publish_workflow_all_external_actions_are_sha_pinned() -> None:
    """Every non-local ``uses:`` is SHA-pinned with a ``# <ref>`` comment, exhaustively.

    The parametrized guard above only checks the actions it names, so a newly
    added external ``uses:`` entry could regress to a floating tag and still pass.
    This pass walks *every* non-local ``uses:`` line in publish.yml and enforces
    ``@<40-char SHA>  # <ref>`` so the hardening cannot silently regress.
    """
    text = PUBLISH_WORKFLOW_PATH.read_text(encoding="utf-8")

    # Collect every uses: line that is not a local (``./``) action reference.
    uses_lines = re.findall(r"^\s*(?:-\s*)?uses:\s*(?!\./)\S+.*", text, re.MULTILINE)
    assert uses_lines, "No external uses: entries found in publish.yml"
    for line in uses_lines:
        assert re.search(r"uses:\s*[^@\s]+@[0-9a-f]{40}\s+#\s+\S+\b", line), (
            f"External action in line '{line.strip()}' is not pinned to a "
            "40-char SHA with a '# <ref>' comment"
        )


@pytest.mark.unit
def test_publish_workflow_all_external_actions_have_exact_version_comments() -> None:
    """Dependabot leaves bare-major comments unchanged, so a major bump can pass the
    major-version guard with a stale label. setup-node was labelled v6 while pinned to v7.1.0.
    """
    text = PUBLISH_WORKFLOW_PATH.read_text(encoding="utf-8")
    uses_lines = list(
        re.finditer(r"^[ \t]*(?:-[ \t]*)?uses:[ \t]*(?!\./)(\S+)(.*)", text, re.MULTILINE)
    )
    assert uses_lines, "No external uses: entries found in publish.yml"

    allowed_refs = {"pypa/gh-action-pypi-publish": "release/v1"}
    invalid_lines = []
    for match in uses_lines:
        allowed_ref = allowed_refs.get(_action_name(match[1]))
        expected_ref = re.escape(allowed_ref) if allowed_ref else r"v[0-9]+\.[0-9]+\.[0-9]+"
        if not re.fullmatch(rf"#[ \t]*{expected_ref}", match[2].strip()):
            invalid_lines.append(match[0].strip())
    assert not invalid_lines, "Expected exact release tag comments in publish.yml:\n" + "\n".join(
        invalid_lines
    )


@pytest.mark.unit
@pytest.mark.parametrize("job_name", ["build", "installer-smoke"])
def test_publish_workflow_checkouts_disable_persisted_credentials(job_name: str) -> None:
    """Every checkout in publish.yml sets ``persist-credentials: false``.

    The build job builds and checksums the PyPI distributions, so leaving the
    GITHUB_TOKEN persisted in ``.git/config`` is the highest-stakes omission in
    the repo. This mirrors the same zizmor-driven hardening already enforced on
    every ci.yml checkout.
    """
    job = _job(_publish_workflow(), job_name)
    checkouts = [
        step
        for step in _steps(job)
        if _action_name(str(step.get("uses", ""))) == "actions/checkout"
    ]
    assert checkouts, f"{job_name} job has no checkout step"
    for checkout in checkouts:
        with_config = checkout.get("with", {})
        assert isinstance(with_config, dict)
        assert with_config.get("persist-credentials") is False, (
            f"checkout in {job_name} must set persist-credentials: false"
        )


@pytest.mark.unit
@pytest.mark.parametrize("job_name", ["build", "installer-smoke"])
def test_publish_workflow_setup_uv_disables_cache(job_name: str) -> None:
    """Every ``setup-uv`` in publish.yml sets ``enable-cache: false``.

    The build job builds/checksums the PyPI distributions and installer-smoke
    verifies those checksums, so restoring or uploading a shared uv cache is a
    cache-poisoning vector (flagged by zizmor). ``enable-cache`` defaults to
    ``auto`` (on for GitHub-hosted runners), so the flag must be set
    explicitly; this guard keeps the hardening from silently regressing.
    """
    job = _job(_publish_workflow(), job_name)
    setup_uv_steps = [
        step
        for step in _steps(job)
        if _action_name(str(step.get("uses", ""))) == "astral-sh/setup-uv"
    ]
    assert setup_uv_steps, f"{job_name} job has no setup-uv step"
    for setup_uv in setup_uv_steps:
        with_config = setup_uv.get("with", {})
        assert isinstance(with_config, dict)
        assert with_config.get("enable-cache") is False, (
            f"setup-uv in {job_name} must set enable-cache: false"
        )


@pytest.mark.unit
def test_publish_workflow_generates_manifest_without_removing_checksum_artifact() -> None:
    """The publish workflow creates and uploads both checksum and manifest files."""
    build_job = _job(_publish_workflow(), "build")
    commands = _run_steps(build_job)

    assert "sha256sum dist/* | tee artifacts/release/python-distribution-sha256.txt" in commands
    assert "scripts/generate_install_manifest.py" in commands
    assert "--checksums-file artifacts/release/python-distribution-sha256.txt" in commands
    assert "--output artifacts/release/awf-install-manifest.json" in commands
    assert "--channel auto" in commands

    uploaded_paths = _uploaded_paths(build_job)
    assert "artifacts/release/python-distribution-sha256.txt" in uploaded_paths
    assert "artifacts/release/awf-install-manifest.json" in uploaded_paths


def _jobs(workflow: dict[str, Any]) -> dict[str, Any]:
    """Return the workflow jobs mapping."""
    jobs = workflow.get("jobs", {})
    assert isinstance(jobs, dict)
    return jobs


@pytest.mark.unit
def test_publish_workflow_build_verifies_release_artifact_drift() -> None:
    """The build job runs the drift gate over the generated manifest and checksums."""
    build_job = _job(_publish_workflow(), "build")
    commands = _run_steps(build_job)

    assert "scripts/check_release_artifacts.py" in commands
    assert "--manifest artifacts/release/awf-install-manifest.json" in commands
    assert "--checksums-file artifacts/release/python-distribution-sha256.txt" in commands
    assert "--dist-dir dist" in commands

    # The drift check must run after the manifest is generated.
    step_names = [str(step.get("name")) for step in _steps(build_job)]
    assert "Verify release artifact drift" in step_names


@pytest.mark.unit
def test_publish_workflow_has_installer_smoke_job_consuming_release_artifacts() -> None:
    """A dedicated installer-smoke job consumes the uploaded artifacts and runs install.sh."""
    workflow = _publish_workflow()
    jobs = _jobs(workflow)
    assert {"build", "installer-smoke", "publish"}.issubset(jobs)

    smoke_job = _job(workflow, "installer-smoke")
    needs = smoke_job.get("needs")
    needs_set = {needs} if isinstance(needs, str) else set(needs or [])
    assert "build" in needs_set

    # Downloads the two release artifacts built by the build job.
    downloaded = {
        step.get("with", {}).get("name")
        for step in _steps(smoke_job)
        if _action_name(str(step.get("uses", ""))) == "actions/download-artifact"
    }
    assert "python-distributions" in downloaded
    assert "python-distribution-checksums" in downloaded

    # Checks out the repo (for install.sh + scripts) and runs the smoke generator.
    assert any(
        str(step.get("uses", "")).startswith("actions/checkout") for step in _steps(smoke_job)
    )
    commands = _run_steps(smoke_job)
    assert "scripts/release_smoke.py" in commands
    assert "--run" in commands
    # The smoke must be driven via the script, never a raw install.sh invocation.
    # Ignore comment lines (the script's purpose is documented in a comment that
    # mentions install.sh); only executable command lines are asserted against.
    executable_commands = "\n".join(
        line for line in commands.splitlines() if not line.lstrip().startswith("#")
    )
    assert "packaging/install.sh" not in executable_commands


@pytest.mark.unit
def test_publish_workflow_installer_smoke_guarded_on_generated_manifest() -> None:
    """installer-smoke must skip when the build job did not produce a manifest.

    On non-release refs ``generate_install_manifest.py`` SKIPs and removes the
    manifest while the checksum file survives, so the upload still succeeds.
    ``release_smoke.py`` hard-fails without the manifest, so the job has to be
    gated on a build-job output rather than run unconditionally.
    """
    workflow = _publish_workflow()
    build_job = _job(workflow, "build")

    # The build job exposes a manifest_generated output wired from the build step.
    outputs = build_job.get("outputs", {})
    assert isinstance(outputs, dict)
    assert "manifest_generated" in outputs

    build_step = _step_named(build_job, "Build wheel and sdist")
    assert build_step.get("id") == "build"
    assert str(outputs["manifest_generated"]) == ("${{ steps.build.outputs.manifest_generated }}")

    build_commands = _run_steps(build_job)
    assert 'echo "manifest_generated=true" >> "${GITHUB_OUTPUT}"' in build_commands
    assert 'echo "manifest_generated=false" >> "${GITHUB_OUTPUT}"' in build_commands

    # The installer-smoke job only runs when a manifest was generated.
    smoke_job = _job(workflow, "installer-smoke")
    condition = str(smoke_job.get("if", ""))
    assert "needs.build.outputs.manifest_generated == 'true'" in condition


@pytest.mark.unit
def test_publish_workflow_publish_job_keeps_manual_trusted_publishing_gate() -> None:
    """The publish job stays gated on manual dispatch with a non-none target (AC4)."""
    workflow = _publish_workflow()
    publish_job = _job(workflow, "publish")

    condition = str(publish_job.get("if", ""))
    assert "workflow_dispatch" in condition
    assert "inputs.publish_target != 'none'" in condition

    publish_steps = _steps(publish_job)
    assert any(
        _action_name(str(step.get("uses", ""))) == "pypa/gh-action-pypi-publish"
        for step in publish_steps
    )


@pytest.mark.unit
def test_publish_workflow_gates_real_pypi_publishes_on_tag_ref() -> None:
    """Real PyPI publishes must be limited to tag dispatches, not arbitrary branches.

    ``workflow_dispatch`` can target any branch, so without an explicit guard a
    development branch could select ``publish_target=pypi`` and push straight to
    the production index, bypassing the tagged-release path. The publish
    condition must require either a non-pypi target or a tag ref. ``testpypi``
    dispatches from a branch stay unrestricted (AC4), so the guard must only
    bind ``pypi``.
    """
    workflow = _publish_workflow()
    publish_job = _job(workflow, "publish")
    condition = str(publish_job.get("if", ""))

    # pypi is only permitted when the dispatch is for a tag ref...
    assert "inputs.publish_target != 'pypi' || github.ref_type == 'tag'" in condition
    # ...but the guard must not also restrict testpypi (still branch-allowed).
    assert "inputs.publish_target != 'testpypi'" not in condition


@pytest.mark.unit
def test_publish_workflow_publish_job_gated_on_installer_smoke() -> None:
    """Publishing must depend on installer-smoke so a failed smoke check blocks release."""
    workflow = _publish_workflow()
    publish_job = _job(workflow, "publish")

    needs = publish_job.get("needs")
    needs_set = {needs} if isinstance(needs, str) else set(needs or [])
    assert "build" in needs_set
    assert "installer-smoke" in needs_set


@pytest.mark.unit
def test_publish_workflow_publish_not_silently_skipped_when_smoke_skips() -> None:
    """A workflow_dispatch publish must not be silently skipped by a skipped smoke job.

    GitHub Actions propagates a ``skipped`` status from any ``needs`` job to
    dependents whose ``if`` omits ``always()``. ``installer-smoke`` skips on
    non-release refs (no manifest), so without ``always()`` a manual
    ``publish_target=testpypi`` dispatch from a development branch would be
    silently skipped, defeating the manual gate (AC4). The publish condition
    must therefore use ``always()`` and gate explicitly on dependency results:
    build must succeed and the smoke must not have failed, while a *skipped*
    smoke (no manifest to verify) still allows the manual publish to proceed.
    """
    workflow = _publish_workflow()
    publish_job = _job(workflow, "publish")
    condition = str(publish_job.get("if", ""))

    # always() defeats the implicit skip-propagation from installer-smoke.
    assert "always()" in condition
    # Build must have succeeded for there to be artifacts to publish.
    assert "needs.build.result == 'success'" in condition
    # A failed (or cancelled) smoke still blocks the release...
    assert "needs.installer-smoke.result != 'failure'" in condition
    assert "needs.installer-smoke.result != 'cancelled'" in condition
    # ...but a skipped smoke must not be treated as a blocker, so the condition
    # must not require the smoke to have succeeded outright.
    assert "needs.installer-smoke.result == 'success'" not in condition


@pytest.mark.unit
def test_publish_workflow_does_not_treat_v_prefixed_branch_as_release_tag() -> None:
    """Manual dispatch from a v-prefixed branch must still use the version tag."""
    build_job = _job(_publish_workflow(), "build")
    checkout = _step_named(build_job, "Checkout source")
    checkout_config = checkout.get("with", {})
    assert isinstance(checkout_config, dict)
    assert checkout_config.get("fetch-tags") is True

    commands = _run_steps(build_job)
    assert 'if [[ "${GITHUB_REF_TYPE:-}" == "tag" && "${GITHUB_REF_NAME:-}" == v* ]]' in commands
    assert 'TAG="${GITHUB_REF_NAME}"' in commands
    assert 'TAG="v${VERSION}"' in commands
    assert 'TAG="${GITHUB_REF_NAME:-v${VERSION}}"' not in commands
