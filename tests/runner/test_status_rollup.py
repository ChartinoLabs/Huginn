"""Unit and integration tests for runner status rollup precedence."""

from pathlib import Path

import pytest

from huginn.enums import BlockKind, ResultStatus
from huginn.models import (
    ExecutedPhase,
    ExecutedScenario,
    ExecutedTestCase,
    ExecutedTestCaseGroup,
    RunAbort,
)
from huginn.runner import (
    _build_summary,
    _derive_group_status,
    _derive_phase_status,
    _derive_scenario_status,
    _derive_status_from_values,
)

from .conftest import load_report, run_outcome_plan, stage_outcome_plan


def _case(
    test_id: str,
    status: ResultStatus,
    *,
    block_kind: BlockKind | None = None,
) -> ExecutedTestCase:
    return ExecutedTestCase(
        scenario="s1",
        phase="p1",
        group="g1",
        test_id=test_id,
        title=test_id,
        status=status.value,
        block_kind=block_kind.value if block_kind is not None else None,
    )


@pytest.mark.parametrize(
    ("statuses", "has_hook_abort", "expected"),
    [
        ([], False, ResultStatus.PASSED),
        ([], True, ResultStatus.BLOCKED),
        ([ResultStatus.PASSED.value], False, ResultStatus.PASSED),
        ([ResultStatus.NOT_APPLICABLE.value], False, ResultStatus.NOT_APPLICABLE),
        ([ResultStatus.SKIPPED.value], False, ResultStatus.SKIPPED),
        ([ResultStatus.BLOCKED.value], False, ResultStatus.BLOCKED),
        (
            [ResultStatus.SKIPPED.value, ResultStatus.NOT_APPLICABLE.value],
            False,
            ResultStatus.SKIPPED,
        ),
        (
            [ResultStatus.BLOCKED.value, ResultStatus.SKIPPED.value],
            False,
            ResultStatus.BLOCKED,
        ),
        (
            [ResultStatus.BLOCKED.value, ResultStatus.NOT_APPLICABLE.value],
            False,
            ResultStatus.BLOCKED,
        ),
        (
            [
                ResultStatus.BLOCKED.value,
                ResultStatus.SKIPPED.value,
                ResultStatus.NOT_APPLICABLE.value,
            ],
            False,
            ResultStatus.BLOCKED,
        ),
        (
            [
                ResultStatus.PASSED.value,
                ResultStatus.SKIPPED.value,
                ResultStatus.NOT_APPLICABLE.value,
            ],
            False,
            ResultStatus.PASSED,
        ),
        (
            [ResultStatus.PASSED.value, ResultStatus.BLOCKED.value],
            False,
            ResultStatus.PASSED,
        ),
        (
            [ResultStatus.PASSED.value, ResultStatus.BLOCKED.value],
            True,
            ResultStatus.BLOCKED,
        ),
        (
            [
                ResultStatus.PASSED.value,
                ResultStatus.LOST_APPLICABILITY.value,
                ResultStatus.BLOCKED.value,
            ],
            True,
            ResultStatus.LOST_APPLICABILITY,
        ),
        (
            [
                ResultStatus.PASSED.value,
                ResultStatus.FAILED.value,
                ResultStatus.BLOCKED.value,
            ],
            True,
            ResultStatus.FAILED,
        ),
        (
            [
                ResultStatus.PASSED.value,
                ResultStatus.ERRORED.value,
                ResultStatus.BLOCKED.value,
            ],
            True,
            ResultStatus.ERRORED,
        ),
    ],
)
def test_derive_status_from_values_matrix(
    statuses: list[str],
    has_hook_abort: bool,
    expected: ResultStatus,
) -> None:
    """Status rollup handles hook aborts and zero-passed mixes accurately."""
    assert (
        _derive_status_from_values(statuses, has_hook_abort=has_hook_abort) == expected
    )


def test_hook_abort_overrides_passed_across_group_phase_scenario_and_summary() -> None:
    """A hook-aborted test forces BLOCKED rollup at every enclosing scope."""
    passed_case = _case("t-pass", ResultStatus.PASSED)
    aborted_case = _case(
        "t-abort", ResultStatus.BLOCKED, block_kind=BlockKind.HOOK_ABORT
    )

    group = ExecutedTestCaseGroup(
        identifier="g1",
        status=_derive_group_status([passed_case, aborted_case]).value,
        test_cases=[passed_case, aborted_case],
    )
    assert group.status == ResultStatus.BLOCKED.value

    passed_group = ExecutedTestCaseGroup(
        identifier="g0",
        status=_derive_group_status([passed_case]).value,
        test_cases=[passed_case],
    )
    assert passed_group.status == ResultStatus.PASSED.value

    phase = ExecutedPhase(
        identifier="p1",
        status=_derive_phase_status([passed_group, group]).value,
        test_case_groups=[passed_group, group],
    )
    assert phase.status == ResultStatus.BLOCKED.value

    passed_phase = ExecutedPhase(
        identifier="p0",
        status=_derive_phase_status([passed_group]).value,
        test_case_groups=[passed_group],
    )
    scenario = ExecutedScenario(
        identifier="s1",
        status=_derive_scenario_status([passed_phase, phase]).value,
        phases=[passed_phase, phase],
    )
    assert scenario.status == ResultStatus.BLOCKED.value

    summary = _build_summary(
        [scenario],
        aborted=RunAbort(hook="lock", event="test_case_start", reason="Stop"),
    )
    assert summary.status == ResultStatus.BLOCKED.value
    assert summary.passed == 3
    assert summary.blocked == 1
    assert summary.learning_mode_blocked == 0


def test_learning_mode_blocked_with_passed_keeps_passed_rollup() -> None:
    """Learning-mode blocks paired with PASSED tests do not turn rollup BLOCKED."""
    passed_case = _case("t-pass", ResultStatus.PASSED)
    learning_blocked = _case(
        "t-block",
        ResultStatus.BLOCKED,
        block_kind=BlockKind.DEPENDENCY_NOT_LEARNED,
    )

    pre_group = ExecutedTestCaseGroup(
        identifier="g-pre",
        status=_derive_group_status([passed_case]).value,
        test_cases=[passed_case],
    )
    post_group = ExecutedTestCaseGroup(
        identifier="g-post",
        status=_derive_group_status([learning_blocked]).value,
        test_cases=[learning_blocked],
    )
    pre_phase = ExecutedPhase(
        identifier="pre",
        status=_derive_phase_status([pre_group]).value,
        test_case_groups=[pre_group],
    )
    post_phase = ExecutedPhase(
        identifier="post",
        status=_derive_phase_status([post_group]).value,
        test_case_groups=[post_group],
    )
    scenario = ExecutedScenario(
        identifier="s1",
        status=_derive_scenario_status([pre_phase, post_phase]).value,
        phases=[pre_phase, post_phase],
    )
    summary = _build_summary([scenario])

    assert scenario.status == ResultStatus.PASSED.value
    assert summary.status == ResultStatus.PASSED.value
    assert summary.blocked == 1
    assert summary.learning_mode_blocked == 1


def test_mixed_skipped_and_not_applicable_rolls_up_to_skipped_at_every_level() -> None:
    """Mixed SKIPPED + NOT_APPLICABLE (zero PASSED) never rolls up to PASSED."""
    skipped_case = _case("t-skip", ResultStatus.SKIPPED)
    na_case = _case("t-na", ResultStatus.NOT_APPLICABLE)

    mixed_group = ExecutedTestCaseGroup(
        identifier="g-mixed",
        status=_derive_group_status([skipped_case, na_case]).value,
        test_cases=[skipped_case, na_case],
    )
    assert mixed_group.status == ResultStatus.SKIPPED.value

    skip_group = ExecutedTestCaseGroup(
        identifier="g-skip",
        status=_derive_group_status([skipped_case]).value,
        test_cases=[skipped_case],
    )
    na_group = ExecutedTestCaseGroup(
        identifier="g-na",
        status=_derive_group_status([na_case]).value,
        test_cases=[na_case],
    )
    phase = ExecutedPhase(
        identifier="p-mixed",
        status=_derive_phase_status([skip_group, na_group]).value,
        test_case_groups=[skip_group, na_group],
    )
    assert phase.status == ResultStatus.SKIPPED.value

    skip_phase = ExecutedPhase(
        identifier="p-skip",
        status=ResultStatus.SKIPPED.value,
        test_case_groups=[skip_group],
    )
    na_phase = ExecutedPhase(
        identifier="p-na",
        status=ResultStatus.NOT_APPLICABLE.value,
        test_case_groups=[na_group],
    )
    scenario = ExecutedScenario(
        identifier="s1",
        status=_derive_scenario_status([skip_phase, na_phase]).value,
        phases=[skip_phase, na_phase],
    )
    assert scenario.status == ResultStatus.SKIPPED.value

    summary = _build_summary([scenario])
    assert summary.status == ResultStatus.SKIPPED.value


def test_run_mixed_skipped_and_not_applicable_reports_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end run with only SKIPPED and NOT_APPLICABLE rolls up to skipped."""
    stage_outcome_plan(
        tmp_path,
        {
            "phase-skip": {"test": "skipped-1"},
            "phase-na": {"test": "not_applicable-1"},
        },
    )

    assert run_outcome_plan(tmp_path, monkeypatch) == 0

    report = load_report(tmp_path)
    assert report["summary"]["status"] == "skipped"
    assert report["scenarios"][0]["status"] == "skipped"
    phases = {p["id"]: p["status"] for p in report["scenarios"][0]["phases"]}
    assert phases == {"phase-skip": "skipped", "phase-na": "not_applicable"}
