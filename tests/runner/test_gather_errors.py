"""A device gather_state can't read doesn't stop the others."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner, Result

from huginn import Context, LearningTestCase, ResultStatus, runner
from huginn.cli import app

from .conftest import first_test_case, load_report, stage_runner_fixture


class _Partial(LearningTestCase):
    """leaf-02's output can't be read; leaf-01's can."""

    supports_fail_on_new = True

    async def gather_state(self, context: Context) -> dict[str, Any]:
        return {
            "devices": {"leaf-01": {"value": "up"}},
            "errors": {"leaf-02": "unparseable output"},
        }

    async def compare_state(
        self, *, expected: dict[str, Any], current: dict[str, Any], context: Context
    ) -> None:
        assert "errors" not in current
        assert [d.name for d in context.targets] == ["leaf-01"]
        for name, state in current["devices"].items():
            ok = expected["devices"].get(name) == state
            context.results.add_result(
                ResultStatus.PASSED if ok else ResultStatus.FAILED, f"{name}: value"
            )


def _run(mode: str) -> Result:
    return CliRunner().invoke(
        app,
        [
            "run",
            "--mode",
            mode,
            "--testbed",
            "testbed.yaml",
            "--plan",
            "test_plan.yaml",
        ],
        catch_exceptions=False,
    )


def test_errored_device_is_reported_and_the_rest_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Learning saves leaf-01 and errors; testing checks leaf-01 and errors."""
    stage_runner_fixture(tmp_path, "lost_applicability")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "test_plan.yaml").write_text(
        "test_cases:\n"
        "  check: {title: Check, job: jobs/test_verify_feature.py,"
        " target: {devices: [leaf-01, leaf-02]}}\n"
        "test_case_groups:\n  g: {tests: [check]}\n"
        "scenarios:\n  s: {phases: {p: {test_case_groups: [g]}}}\n"
    )
    monkeypatch.setattr(runner, "load_test_case_class", Mock(return_value=_Partial))

    _run("learning")
    case = first_test_case(load_report(tmp_path))
    assert case["status"] == "errored"
    assert json.loads(Path("parameters/check.json").read_text()) == {
        "devices": {"leaf-01": {"value": "up"}}
    }
    statuses = [(c["status"], c["message"]) for c in case["checks"]]
    assert ("errored", "leaf-02: unparseable output") in statuses
    assert not [s for s in statuses if s[0] == "not_applicable"]

    _run("testing")
    case = first_test_case(load_report(tmp_path))
    statuses = [(c["status"], c["message"]) for c in case["checks"]]
    assert case["status"] == "errored"
    assert ("passed", "leaf-01: value") in statuses
    assert ("errored", "leaf-02: unparseable output") in statuses
    assert {s[0] for s in statuses} == {"passed", "errored"}
