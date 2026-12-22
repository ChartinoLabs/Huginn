"""Tests for learning mode: parameter persistence, deduplication, and skipping."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from huginn.cli import app

from .conftest import (
    first_test_case,
    load_report,
    phase_cases,
    phases_by_name,
    stage_runner_fixture,
)


def test_run_learning_mode_persists_parameters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Learning mode writes learned parameters for the executing test case."""
    stage_runner_fixture(tmp_path, "learning_testing_parameters")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "run",
            "--mode",
            "learning",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    parameter_path = tmp_path / "parameters" / "1.0.0.json"
    assert parameter_path.exists()
    saved = json.loads(parameter_path.read_text(encoding="utf-8"))
    assert saved == {
        "target_count": 1,
        "target_names": ["leaf-01"],
    }


def test_run_learning_mode_writes_html_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Learning mode writes the standard HTML report alongside run results."""
    stage_runner_fixture(tmp_path, "learning_testing_parameters")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "run",
            "--mode",
            "learning",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert (tmp_path / "reports" / "latest" / "index.html").exists()
    assert "Report:" in result.stdout
    assert "index.html" in result.stdout


def test_run_learning_mode_deduplicates_reused_test_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Learning mode executes a reused test id once across scenarios."""
    stage_runner_fixture(tmp_path, "duplicate_learning_parameters")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "run",
            "--mode",
            "learning",
            "--legacy-output",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert result.stdout.count("Starting test: 1.0.0") == 1
    assert (
        "Skipping test: 1.0.0 (Learn shared parameters once) already learned "
        "earlier in this run" in result.stdout
    )
    invocation_counter = json.loads(
        (tmp_path / "learning-invocations.json").read_text(encoding="utf-8")
    )
    assert invocation_counter == {"count": 1}

    report_data = load_report(tmp_path)
    scenarios = report_data["scenarios"]
    assert [scenario["id"] for scenario in scenarios] == ["scenario-1", "scenario-2"]
    assert first_test_case(report_data)["status"] == "passed"
    second_test_case = scenarios[1]["phases"][0]["test_case_groups"][0]["test_cases"][0]
    assert second_test_case["status"] == "passed"


def test_run_learning_mode_skips_non_learning_testcases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Learning mode skips tests that do not inherit LearningTestCase."""
    stage_runner_fixture(tmp_path, "passed")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "run",
            "--mode",
            "learning",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report_data = load_report(tmp_path)
    test_case = first_test_case(report_data)
    assert test_case["status"] == "skipped"
    assert "inherit LearningTestCase" in test_case["error"]
    assert report_data["summary"]["skipped"] == 1


def _write_four_device_testbed(tmp_path: Path) -> None:
    """Write a testbed with four devices across two groups and two OS types."""
    devices = {
        "r1": {"os": "nxos", "groups": ["site-a"]},
        "r2": {"os": "nxos", "groups": ["site-a"]},
        "r3": {"os": "eos", "groups": ["site-b"]},
        "r4": {"os": "eos", "groups": ["site-b"]},
    }
    testbed = {
        "devices": {
            name: {
                "os": spec["os"],
                "groups": spec["groups"],
                "credentials": {
                    "default": {"username": "admin", "password": "admin"},
                },
                "connections": {
                    "ssh": {
                        "protocol": "ssh",
                        "host": f"10.0.0.{index}",
                        "port": 22,
                        "credential": "default",
                    }
                },
            }
            for index, (name, spec) in enumerate(devices.items(), start=1)
        }
    }
    (tmp_path / "testbed.yaml").write_text(
        yaml.safe_dump(testbed),
        encoding="utf-8",
    )


def _stage_multi_phase_learning_plan(
    tmp_path: Path,
    *,
    phases: dict[str, dict[str, Any]],
    groups: dict[str, dict[str, Any]],
    job: str = "jobs/test_verify_learning_deduplication.py",
) -> None:
    """Stage the deduplication fixture with a custom multi-phase plan."""
    stage_runner_fixture(tmp_path, "duplicate_learning_parameters")
    _write_four_device_testbed(tmp_path)
    plan = {
        "test_cases": {
            "1.0.0": {
                "title": "Learn shared parameters",
                "job": job,
            }
        },
        "test_case_groups": groups,
        "scenarios": {
            "scenario-1": {
                "phases": phases,
            }
        },
    }
    (tmp_path / "test_plan.yaml").write_text(
        yaml.safe_dump(plan),
        encoding="utf-8",
    )


def test_learning_mode_does_not_cache_empty_target_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty-target SKIPPED phase does not block a later phase from learning."""
    _stage_multi_phase_learning_plan(
        tmp_path,
        groups={
            "empty-group": {"tests": ["1.0.0"], "target": {"os": ["iosxe"]}},
            "valid-group": {"tests": ["1.0.0"], "target": {"devices": ["r1", "r2"]}},
            "trailing-empty": {"tests": ["1.0.0"], "target": {"os": ["iosxe"]}},
        },
        phases={
            "phase-1": {"test_case_groups": ["empty-group"]},
            "phase-2": {"test_case_groups": ["valid-group"]},
            "phase-3": {"test_case_groups": ["trailing-empty"]},
        },
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--mode",
            "learning",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.stdout
    phases = phases_by_name(tmp_path)
    assert phase_cases(phases["phase-1"])[0]["status"] == "skipped"
    assert phase_cases(phases["phase-1"])[0]["skip_kind"] == "no_matching_targets"
    assert phase_cases(phases["phase-2"])[0]["status"] == "passed"
    assert phase_cases(phases["phase-3"])[0]["status"] == "skipped"
    assert phase_cases(phases["phase-3"])[0]["skip_kind"] == "no_matching_targets"

    parameter_path = tmp_path / "parameters" / "1.0.0.json"
    assert parameter_path.exists()
    assert json.loads(parameter_path.read_text(encoding="utf-8")) == {
        "target_names": ["r1", "r2"]
    }
    assert json.loads(
        (tmp_path / "learning-invocations.json").read_text(encoding="utf-8")
    ) == {"count": 1}


def test_learning_mode_does_not_cache_target_resolution_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target-resolution ERRORED phase does not block a later phase from learning."""
    _stage_multi_phase_learning_plan(
        tmp_path,
        groups={
            "broken-group": {
                "tests": ["1.0.0"],
                "target": {"devices": ["missing-device"]},
            },
            "valid-group": {"tests": ["1.0.0"], "target": {"devices": ["r1", "r2"]}},
        },
        phases={
            "phase-1": {"test_case_groups": ["broken-group"]},
            "phase-2": {"test_case_groups": ["valid-group"]},
        },
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--mode",
            "learning",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 1
    phases = phases_by_name(tmp_path)
    first_case = phase_cases(phases["phase-1"])[0]
    second_case = phase_cases(phases["phase-2"])[0]
    assert first_case["status"] == "errored"
    assert first_case["error_code"] == "validation_error"
    assert "missing-device" in first_case["error"]
    assert second_case["status"] == "passed"

    parameter_path = tmp_path / "parameters" / "1.0.0.json"
    assert parameter_path.exists()
    assert json.loads(parameter_path.read_text(encoding="utf-8")) == {
        "target_names": ["r1", "r2"]
    }
    assert json.loads(
        (tmp_path / "learning-invocations.json").read_text(encoding="utf-8")
    ) == {"count": 1}


def test_learning_mode_reuses_cache_for_identical_target_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two phases resolving to the same target set reuse a single learned execution."""
    _stage_multi_phase_learning_plan(
        tmp_path,
        groups={
            "group-a": {"tests": ["1.0.0"], "target": {"devices": ["r1", "r2"]}},
            "group-b": {"tests": ["1.0.0"], "target": {"devices": ["r2", "r1"]}},
        },
        phases={
            "phase-1": {"test_case_groups": ["group-a"]},
            "phase-2": {"test_case_groups": ["group-b"]},
        },
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--mode",
            "learning",
            "--legacy-output",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.stdout
    phases = phases_by_name(tmp_path)
    assert phase_cases(phases["phase-1"])[0]["status"] == "passed"
    assert phase_cases(phases["phase-2"])[0]["status"] == "passed"
    assert result.stdout.count("Starting test: 1.0.0") == 1
    assert json.loads(
        (tmp_path / "learning-invocations.json").read_text(encoding="utf-8")
    ) == {"count": 1}
    assert json.loads(
        (tmp_path / "parameters" / "1.0.0.json").read_text(encoding="utf-8")
    ) == {"target_names": ["r1", "r2"]}


def test_learning_mode_rejects_conflicting_target_sets_without_overwriting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Conflicting non-empty target sets for one test ID error without overwriting."""
    _stage_multi_phase_learning_plan(
        tmp_path,
        groups={
            "group-a": {"tests": ["1.0.0"], "target": {"devices": ["r1", "r2"]}},
            "group-b": {"tests": ["1.0.0"], "target": {"devices": ["r3", "r4"]}},
        },
        phases={
            "phase-1": {"test_case_groups": ["group-a"]},
            "phase-2": {"test_case_groups": ["group-b"]},
        },
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--mode",
            "learning",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 1
    phases = phases_by_name(tmp_path)
    first_case = phase_cases(phases["phase-1"])[0]
    second_case = phase_cases(phases["phase-2"])[0]
    assert first_case["status"] == "passed"
    assert second_case["status"] == "errored"
    assert second_case["error_code"] == "validation_error"
    assert "1.0.0" in second_case["error"]
    assert "['r1', 'r2']" in second_case["error"]
    assert "['r3', 'r4']" in second_case["error"]
    assert "distinct test IDs" in second_case["error"]

    # First target set's learned parameters remain intact and job ran once.
    assert json.loads(
        (tmp_path / "parameters" / "1.0.0.json").read_text(encoding="utf-8")
    ) == {"target_names": ["r1", "r2"]}
    assert json.loads(
        (tmp_path / "learning-invocations.json").read_text(encoding="utf-8")
    ) == {"count": 1}


def test_learning_mode_does_not_cache_runtime_errored_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runtime ERRORED execution is not cached as learned for a later phase."""
    _stage_multi_phase_learning_plan(
        tmp_path,
        groups={
            "group-a": {"tests": ["1.0.0"], "target": {"devices": ["r1"]}},
        },
        phases={
            "phase-1": {"test_case_groups": ["group-a"]},
            "phase-2": {"test_case_groups": ["group-a"]},
        },
        job="jobs/test_flaky_learning.py",
    )
    (tmp_path / "jobs" / "test_flaky_learning.py").write_text(
        (
            "from pathlib import Path\n"
            "from huginn import Context, LearningTestCase\n\n"
            "class FlakyLearning(LearningTestCase):\n"
            "    async def gather_state(self, context: Context) -> dict[str, object]:\n"
            "        marker = Path('attempted.flag')\n"
            "        if not marker.exists():\n"
            "            marker.write_text('1', encoding='utf-8')\n"
            "            raise RuntimeError('transient failure')\n"
            "        return {'target_names': [d.name for d in context.targets]}\n\n"
            "    async def compare_state(\n"
            "        self,\n"
            "        *,\n"
            "        expected: dict[str, object],\n"
            "        current: dict[str, object],\n"
            "        context: Context,\n"
            "    ) -> None:\n"
            "        return None\n"
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--mode",
            "learning",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 1
    phases = phases_by_name(tmp_path)
    assert phase_cases(phases["phase-1"])[0]["status"] == "errored"
    assert phase_cases(phases["phase-2"])[0]["status"] == "passed"
    assert json.loads(
        (tmp_path / "parameters" / "1.0.0.json").read_text(encoding="utf-8")
    ) == {"target_names": ["r1"]}
