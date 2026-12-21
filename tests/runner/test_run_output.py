"""Tests for the console output of `huginn run`, `validate`, and CLI flags."""

from pathlib import Path

import pytest
import typer
from typer.core import TyperGroup, TyperOption
from typer.testing import CliRunner, Result

from huginn.cli import app

from .conftest import stage_outcome_plan, stage_runner_fixture


def _invoke(
    tmp_path: Path,
    *extra_args: str,
    env: dict[str, str] | None = None,
) -> Result:
    """Run ``huginn run`` against the staged testbed and test plan."""
    return CliRunner().invoke(
        app,
        [
            "run",
            "--mode",
            "testing",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            *extra_args,
        ],
        env=env,
        catch_exceptions=False,
    )


def test_run_output_modern_default_hides_passing_tests_and_shows_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default output renders the header, phase tally, and Phase Summary table."""
    stage_runner_fixture(tmp_path, "passed")
    monkeypatch.chdir(tmp_path)

    result = _invoke(tmp_path)

    assert result.exit_code == 0
    assert "huginn run" in result.stdout
    assert "scenario-1 / phase-1" in result.stdout
    assert "Phase Summary" in result.stdout
    assert "Run PASSED" in result.stdout
    # Passing tests do not get individual lines without --verbose.
    assert "[PASS]" not in result.stdout
    # Dynamic summary table omits zero-only optional columns.
    assert "Err" not in result.stdout
    assert "Block" not in result.stdout
    assert "Skip" not in result.stdout


def test_run_output_verbose_prints_every_test_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--verbose` prints individual lines for passing tests too."""
    stage_runner_fixture(tmp_path, "passed")
    monkeypatch.chdir(tmp_path)

    result = _invoke(tmp_path, "--verbose")

    assert result.exit_code == 0
    assert "[PASS]" in result.stdout
    assert "1.0.0" in result.stdout


def test_run_output_shows_failures_and_collapses_blocked_phase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failing tests print individually; blocked phases collapse to one row."""
    stage_outcome_plan(
        tmp_path,
        {
            "pre": {"test": "passed-1"},
            "validate": {"test": "failed-1", "depends_on": ["pre"]},
            "post": {"test": "passed-2", "depends_on": ["validate"]},
        },
    )
    monkeypatch.chdir(tmp_path)

    result = _invoke(tmp_path)

    assert result.exit_code == 1
    assert "[FAIL]" in result.stdout
    assert "failed-1" in result.stdout
    assert "[PASS]" not in result.stdout
    assert "Phase Summary" in result.stdout
    assert "Block" in result.stdout
    assert "Failures & Blocked" in result.stdout
    assert "post (1 test)" in result.stdout
    assert "Run FAILED" in result.stdout


def test_run_output_legacy_flag_preserves_prior_flat_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--legacy-output` restores the prior flat timestamped output stream."""
    stage_runner_fixture(tmp_path, "passed")
    monkeypatch.chdir(tmp_path)

    result = _invoke(tmp_path, "--legacy-output")

    assert result.exit_code == 0
    assert "Starting run in testing mode" in result.stdout
    assert "Executing scenarios and phases" in result.stdout
    assert "Execution order:" in result.stdout
    assert "Scenario: scenario-1" in result.stdout
    assert "Phase: phase-1" in result.stdout
    assert "Starting scenario: scenario-1" in result.stdout
    assert "  Starting phase: phase-1" in result.stdout
    assert "Run status: passed" in result.stdout
    assert "Summary: total=1 passed=1" in result.stdout
    assert "Run report written to reports/latest/" in result.stdout


def test_run_output_legacy_via_env_and_pyproject_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy output can be opted into via HUGINN_LEGACY_OUTPUT or pyproject.toml."""
    stage_runner_fixture(tmp_path, "passed")
    monkeypatch.chdir(tmp_path)

    env_result = _invoke(tmp_path, env={"HUGINN_LEGACY_OUTPUT": "true"})
    assert env_result.exit_code == 0
    assert "Run status: passed" in env_result.stdout

    (tmp_path / "pyproject.toml").write_text(
        "[tool.huginn]\nlegacy_output = true\nno_color = true\n",
        encoding="utf-8",
    )
    cfg_result = _invoke(tmp_path)
    assert cfg_result.exit_code == 0
    assert "Run status: passed" in cfg_result.stdout


def test_validate_legacy_output_preserves_prior_lines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`huginn validate --legacy-output` prints the prior flat validation lines."""
    stage_runner_fixture(tmp_path, "passed")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "validate",
            "--legacy-output",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert "Starting validation" in result.stdout
    assert "Validation status: passed" in result.stdout
    assert "Validation artifacts written to results/" in result.stdout


@pytest.mark.parametrize(
    "command_path",
    [
        ["run"],
        ["validate"],
        ["reconcile"],
        ["relearn"],
        ["prune"],
        ["execute"],
        ["inject", "new"],
        ["inject", "into"],
        ["import"],
    ],
)
def test_every_output_command_exposes_no_color_and_legacy_output(
    command_path: list[str],
) -> None:
    """Every command that prints output accepts --no-color and --legacy-output."""
    command = typer.main.get_command(app)
    for part in command_path:
        assert isinstance(command, TyperGroup)
        command = command.commands[part]
    option_names = {
        param.name for param in command.params if isinstance(param, TyperOption)
    }
    assert "no_color" in option_names
    assert "legacy_output" in option_names
