"""Learning reports what it saved even when some devices have no data."""

from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from huginn import Context, LearningTestCase, ResultStatus, runner
from huginn.cli import app

from .conftest import first_test_case, load_report, stage_runner_fixture


class _OneEmpty(LearningTestCase):
    """leaf-01 has data; leaf-02 has none."""

    async def gather_state(self, context: Context) -> dict[str, Any]:
        context.results.add_result(ResultStatus.NOT_APPLICABLE, "leaf-02: no data")
        return {"devices": {"leaf-01": {"value": "up"}}}

    async def compare_state(
        self, *, expected: dict[str, Any], current: dict[str, Any], context: Context
    ) -> None:
        context.results.add_result(ResultStatus.PASSED, "leaf-01: value")


def test_learning_passes_when_some_devices_are_learned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One device learned and one without data is passed, not not_applicable."""
    stage_runner_fixture(tmp_path, "lost_applicability")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "test_plan.yaml").write_text(
        "test_cases:\n"
        "  check: {title: Check, job: jobs/test_verify_feature.py,"
        " target: {devices: [leaf-01, leaf-02]}}\n"
        "test_case_groups:\n  g: {tests: [check]}\n"
        "scenarios:\n  s: {phases: {p: {test_case_groups: [g]}}}\n"
    )
    monkeypatch.setattr(runner, "load_test_case_class", Mock(return_value=_OneEmpty))
    CliRunner().invoke(
        app,
        [
            "run",
            "--mode",
            "learning",
            "--testbed",
            "testbed.yaml",
            "--plan",
            "test_plan.yaml",
        ],
        catch_exceptions=False,
    )
    case = first_test_case(load_report(tmp_path))
    assert case["status"] == "passed"
    assert [c["status"] for c in case["checks"]] == ["not_applicable", "passed"]
