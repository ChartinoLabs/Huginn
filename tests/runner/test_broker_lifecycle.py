"""Tests for runtime broker planning, connection and teardown during a run."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from huginn.cli import app
from huginn.enums import BrokerType
from huginn.runtime_broker import RuntimeBrokerError

from .conftest import (
    _FakeRuntimeBroker,
    first_test_case,
    invoke_cli,
    load_report,
    stage_runner_fixture,
)


def test_runner_plans_brokers_from_job_declarations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner uses job-declared broker requirements from validation planning."""
    stage_runner_fixture(tmp_path, "job_declared_netconf")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "run",
            "--mode",
            "testing",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert _FakeRuntimeBroker.last_required_brokers == {BrokerType.NETCONF}
    report_data = load_report(tmp_path)
    checks = first_test_case(report_data)["checks"]
    assert checks[0]["message"] == "get:leaf-01:/interfaces"


def test_runner_disconnects_once_per_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner tears down runtime broker once after all test cases."""
    stage_runner_fixture(tmp_path, "connection_reuse")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "run",
            "--mode",
            "testing",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert _FakeRuntimeBroker.connect_invocations == 1
    assert _FakeRuntimeBroker.disconnect_invocations == 1


@pytest.mark.parametrize(("status", "exit_code"), [("passed", 0), ("failed", 1)])
def test_close_failure_preserves_run_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, exit_code: int
) -> None:
    """A teardown failure leaves the exit code, results and both reports intact."""
    stage_runner_fixture(tmp_path, status)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        _FakeRuntimeBroker,
        "disconnect_targets",
        AsyncMock(side_effect=RuntimeBrokerError("spine-01 channel closed")),
    )

    result = invoke_cli(tmp_path, "run", "--mode", "testing")

    assert result.exit_code == exit_code
    assert load_report(tmp_path)["summary"]["status"] == status
    assert (tmp_path / "reports/latest/index.html").is_file()
    assert list((tmp_path / "results").glob("*/junit.xml"))
    assert "spine-01 channel closed" in (tmp_path / "huginn.log").read_text()


def test_close_failure_preserves_run_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception during execution still propagates when teardown also fails."""
    stage_runner_fixture(tmp_path, "passed")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "huginn.runner._execute_scenarios",
        AsyncMock(side_effect=ValueError("run error")),
    )
    monkeypatch.setattr(
        _FakeRuntimeBroker,
        "disconnect_targets",
        AsyncMock(side_effect=RuntimeBrokerError("spine-01 channel closed")),
    )

    with pytest.raises(ValueError, match="run error"):
        invoke_cli(tmp_path, "run", "--mode", "testing")
