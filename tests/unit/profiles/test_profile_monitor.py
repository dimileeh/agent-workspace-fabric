"""Workspace profile monitor-policy schema tests.

Split out of ``test_profiles`` to keep each first-party file under the
line-count guardrail. Covers the ``monitor`` schema fields: the initial
review grace period, the ``require_ci`` opt-out (#469), the
non-check-reviewer settle policy, and the ``awaiting_required_checks_grace_seconds``
operator knob (#662) that exposes the #656 grace (including its documented
``<= 0`` disable escape hatch).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from awf.profiles.models import ProfileMonitor, WorkspaceProfile
from awf.runtime.pr_monitor import MonitorConfig


@pytest.mark.unit
def test_profile_schema_accepts_monitor_initial_review_grace() -> None:
    profile = WorkspaceProfile.model_validate(
        {
            "name": "python-explicit",
            "monitor": {"initial_review_grace_period_seconds": 120},
        }
    )
    assert profile.monitor.initial_review_grace_period_seconds == 120


@pytest.mark.unit
def test_profile_monitor_require_ci_defaults_true() -> None:
    # Safe default: an operator must explicitly opt out of CI (#469).
    profile = WorkspaceProfile.model_validate({"name": "python-explicit"})
    assert profile.monitor.require_ci is True


@pytest.mark.unit
def test_profile_schema_accepts_require_ci_false() -> None:
    profile = WorkspaceProfile.model_validate(
        {
            "name": "python-explicit",
            "monitor": {"require_ci": False},
        }
    )
    assert profile.monitor.require_ci is False


@pytest.mark.unit
def test_profile_schema_accepts_non_check_reviewer_monitor_policy() -> None:
    profile = WorkspaceProfile.model_validate(
        {
            "name": "python-explicit",
            "monitor": {
                "non_check_reviewer_settle_seconds": 45,
                "non_check_reviewer_logins": [
                    " Greptile-Apps ",
                    "greptile-apps[bot]",
                    "Reviewer.Bot",
                    "reviewer bot [bot]",
                    "custom-reviewer",
                ],
            },
        }
    )

    assert profile.monitor.non_check_reviewer_settle_seconds == 45
    assert profile.monitor.non_check_reviewer_logins == [
        "greptile-apps",
        "reviewer-bot",
        "custom-reviewer",
    ]


@pytest.mark.unit
def test_profile_schema_accepts_disabled_or_empty_non_check_reviewer_policy() -> None:
    profile = WorkspaceProfile.model_validate(
        {
            "name": "python-explicit",
            "monitor": {
                "non_check_reviewer_settle_seconds": 0,
                "non_check_reviewer_logins": [],
            },
        }
    )

    assert profile.monitor.non_check_reviewer_settle_seconds == 0
    assert profile.monitor.non_check_reviewer_logins == []


@pytest.mark.unit
def test_profile_monitor_awaiting_required_checks_grace_defaults_600() -> None:
    # Mirrors the MonitorConfig dataclass default, so profiles that omit it
    # get byte-identical behavior to the pre-#662 hard-coded 600s (#662).
    profile = WorkspaceProfile.model_validate({"name": "python-explicit"})
    assert profile.monitor.awaiting_required_checks_grace_seconds == 600.0


@pytest.mark.unit
def test_profile_schema_accepts_awaiting_required_checks_grace_seconds() -> None:
    profile = WorkspaceProfile.model_validate(
        {
            "name": "python-explicit",
            "monitor": {"awaiting_required_checks_grace_seconds": 120},
        }
    )
    assert profile.monitor.awaiting_required_checks_grace_seconds == 120


@pytest.mark.unit
def test_profile_schema_accepts_awaiting_required_checks_grace_seconds_zero_or_negative() -> None:
    # The field docstring documents ``<= 0`` as the disable escape hatch, so
    # 0 and negative values must parse (#662).
    for value in (0, -1):
        profile = WorkspaceProfile.model_validate(
            {
                "name": "python-explicit",
                "monitor": {"awaiting_required_checks_grace_seconds": value},
            }
        )
        assert profile.monitor.awaiting_required_checks_grace_seconds == float(value)


@pytest.mark.unit
def test_profile_schema_rejects_awaiting_required_checks_grace_seconds_above_86400() -> None:
    # Bounds parity with the existing monitor knobs (upper bound 86400s).
    with pytest.raises(ValidationError):
        WorkspaceProfile.model_validate(
            {
                "name": "python-explicit",
                "monitor": {"awaiting_required_checks_grace_seconds": 86401},
            }
        )


@pytest.mark.unit
def test_profile_monitor_pr_head_sync_grace_defaults_600() -> None:
    """The profile PR-head sync grace defaults to 600 seconds."""
    # Mirrors the MonitorConfig dataclass default (#1167).
    profile = WorkspaceProfile.model_validate({"name": "python-explicit"})
    assert profile.monitor.pr_head_sync_grace_seconds == 600.0


@pytest.mark.unit
def test_profile_schema_accepts_pr_head_sync_grace_seconds_including_park_immediately() -> None:
    """The schema accepts positive, zero, and negative PR-head sync grace values."""
    # The field docstring documents ``<= 0`` as "park immediately", so 0 and
    # negative values must parse alongside a positive window (#1167).
    for value in (120, 0, -1):
        profile = WorkspaceProfile.model_validate(
            {
                "name": "python-explicit",
                "monitor": {"pr_head_sync_grace_seconds": value},
            }
        )
        assert profile.monitor.pr_head_sync_grace_seconds == float(value)


@pytest.mark.unit
def test_profile_schema_rejects_pr_head_sync_grace_seconds_above_86400() -> None:
    """The schema rejects a PR-head sync grace above 86400 seconds."""
    # Bounds parity with the existing monitor knobs (upper bound 86400s).
    with pytest.raises(ValidationError):
        WorkspaceProfile.model_validate(
            {
                "name": "python-explicit",
                "monitor": {"pr_head_sync_grace_seconds": 86401},
            }
        )


@pytest.mark.unit
def test_profile_monitor_auto_merge_defaults_off() -> None:
    # Omitting the block resolves to the uniform default (off).
    profile = WorkspaceProfile.model_validate({"name": "python-explicit"})
    assert profile.monitor.auto_merge.default is False
    assert profile.monitor.auto_merge.by_base_branch == {}


@pytest.mark.unit
def test_profile_schema_accepts_structured_auto_merge_block() -> None:
    profile = WorkspaceProfile.model_validate(
        {
            "name": "python-explicit",
            "monitor": {
                "auto_merge": {
                    "default": True,
                    "by_base_branch": {"development": True, "main": False},
                }
            },
        }
    )
    assert profile.monitor.auto_merge.default is True
    assert profile.monitor.auto_merge.by_base_branch == {"development": True, "main": False}


@pytest.mark.unit
def test_profile_monitor_auto_merge_round_trips() -> None:
    profile = WorkspaceProfile.model_validate(
        {
            "name": "python-explicit",
            "monitor": {"auto_merge": {"default": True, "by_base_branch": {"main": False}}},
        }
    )
    dumped = profile.model_dump(mode="json", by_alias=True)
    restored = WorkspaceProfile.model_validate(dumped)
    assert restored.monitor.auto_merge.default is True
    assert restored.monitor.auto_merge.by_base_branch == {"main": False}


@pytest.mark.unit
def test_profile_monitor_auto_merge_rejects_non_bool_by_base_branch() -> None:
    with pytest.raises(ValidationError):
        WorkspaceProfile.model_validate(
            {
                "name": "python-explicit",
                "monitor": {"auto_merge": {"by_base_branch": {"main": "yes"}}},
            }
        )


@pytest.mark.unit
def test_profile_monitor_auto_merge_rejects_non_bool_default() -> None:
    with pytest.raises(ValidationError):
        WorkspaceProfile.model_validate(
            {
                "name": "python-explicit",
                "monitor": {"auto_merge": {"default": "yes"}},
            }
        )


@pytest.mark.unit
def test_profile_monitor_auto_merge_forbids_extra_keys() -> None:
    with pytest.raises(ValidationError):
        WorkspaceProfile.model_validate(
            {
                "name": "python-explicit",
                "monitor": {"auto_merge": {"unknown": True}},
            }
        )


@pytest.mark.unit
def test_reviewer_rereview_defaults_are_isolated() -> None:
    first = ProfileMonitor()
    second = ProfileMonitor()
    first_runtime = MonitorConfig()
    second_runtime = MonitorConfig()

    assert first.reviewer_rereview_wait_seconds == 900
    assert first.reviewer_rereview_comments == first_runtime.reviewer_rereview_comments

    first.reviewer_rereview_comments.clear()
    first_runtime.reviewer_rereview_comments.clear()
    assert second.reviewer_rereview_comments == {"greptile-apps": "@greptileai review"}
    assert second_runtime.reviewer_rereview_comments == second.reviewer_rereview_comments


@pytest.mark.unit
@pytest.mark.parametrize("wait", [-1, 0, 12, 86400])
@pytest.mark.parametrize("comments", [{}, {" Custom.Reviewer [bot] ": "  @reviewer review\n"}])
def test_reviewer_rereview_accepts_policy_and_preserves_body(wait, comments) -> None:
    monitor = WorkspaceProfile.model_validate(
        {
            "name": "example",
            "monitor": {
                "reviewer_rereview_comments": comments,
                "reviewer_rereview_wait_seconds": wait,
            },
        }
    ).monitor

    assert monitor.reviewer_rereview_wait_seconds == wait
    assert monitor.reviewer_rereview_comments == (
        {"custom-reviewer": "  @reviewer review\n"} if comments else {}
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "policy",
    [
        {"reviewer_rereview_comments": {f"reviewer-{i}": "review" for i in range(65)}},
        {"reviewer_rereview_comments": {"reviewer": "x" * 4097}},
        {"reviewer_rereview_comments": {"reviewer": "   "}},
        {"reviewer_rereview_comments": {" [bot] ": "review"}},
        {"reviewer_rereview_comments": {"reviewer": "review", "Reviewer[bot]": "review"}},
        {"reviewer_rereview_wait_seconds": 86401},
        {"reviewer_rereview_unknown": True},
    ],
)
def test_reviewer_rereview_rejects_invalid_policy(policy) -> None:
    with pytest.raises(ValidationError):
        WorkspaceProfile.model_validate({"name": "example", "monitor": policy})


@pytest.mark.unit
def test_reviewer_rereview_accepts_mapping_and_body_at_the_limits() -> None:
    comments = {f"reviewer-{index}": "x" * 4096 for index in range(64)}
    profile = WorkspaceProfile.model_validate(
        {"name": "example", "monitor": {"reviewer_rereview_comments": comments}}
    )
    assert profile.monitor.reviewer_rereview_comments == comments
