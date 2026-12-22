"""Integration tests for the CLI validate command."""

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from huginn.cli import app


def test_validate_generates_report_for_valid_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate command writes a passing report for valid inputs."""
    _stage_runner_fixture(tmp_path, "target_selectors")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert report["valid"] is True
    assert report["scenario_order"] == ["scenario-1"]
    assert report["phase_order"] == ["scenario-1.phase-1"]
    assert report["required_brokers"] == ["ssh"]


def test_validate_reports_errors_for_invalid_target_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate command fails when target references unknown device name."""
    _stage_runner_fixture(tmp_path, "unknown_target")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 3
    report = _load_validate_report(tmp_path)
    assert report["valid"] is False
    assert report["errors"][0]["code"] == "validation_error"
    assert any(
        "Unknown target device 'leaf-42'" in error["message"]
        for error in report["errors"]
    )


def test_validate_reports_planning_error_for_job_import_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job that raises while being imported is reported, not raised."""
    _stage_runner_fixture(tmp_path, "job_import_error")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 3
    report = _load_validate_report(tmp_path)
    assert report["valid"] is False
    assert [error["code"] for error in report["errors"]] == ["planning_error"]
    message = report["errors"][0]["message"]
    assert message.startswith("1.0.0: Error importing job file")
    assert "broken_import.py" in message
    assert "ModuleNotFoundError: No module named 'not_installed_pkg'" in message


def test_validate_filters_test_cases_by_tags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate command applies tag filter before reporting cases."""
    _stage_runner_fixture(tmp_path, "tag_filtering")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            "--tags",
            "ospf",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert report["valid"] is True
    assert [case["test_id"] for case in report["test_cases"]] == ["1.0.0"]


def test_validate_reports_targets_inherited_from_nested_groups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate narrows nested tests by every child group's target."""
    _stage_runner_fixture(tmp_path, "nested_group_targets")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    targets = {case["test_id"]: case["targets"] for case in report["test_cases"]}
    assert targets == {"1.0.0": ["leaf-02"], "2.0.0": ["spine-01", "leaf-01"]}
    assert {case["group"] for case in report["test_cases"]} == {"fabric"}


@pytest.mark.parametrize(
    ("option", "value"),
    [("--test-case-group", "leaf-checks"), ("--tags", "nxos")],
    ids=["test-case-group", "tags"],
)
def test_validate_selects_nested_group_by_name_and_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    option: str,
    value: str,
) -> None:
    """--test-case-group and --tags match groups included through nesting."""
    _stage_runner_fixture(tmp_path, "nested_group_targets")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            option,
            value,
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert [
        (case["group"], case["test_id"], case["targets"])
        for case in report["test_cases"]
    ] == [("fabric", "1.0.0", ["leaf-02"])]


def test_validate_with_unmatched_tags_has_empty_execution_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unmatched tags produce a valid but empty validation report."""
    _stage_runner_fixture(tmp_path, "tag_filtering")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            "--tags",
            "isis",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert report["valid"] is True
    assert report["phase_order"] == []
    assert report["test_cases"] == []


def test_validate_supports_file_inventory_plugin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate command resolves testbed via file inventory plugin."""
    _stage_runner_fixture(tmp_path, "tag_filtering")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--inventory-plugin",
            "file:testbed.yaml",
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert report["valid"] is True


def test_validate_reports_inventory_plugin_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate command reports unsupported inventory plugin errors."""
    _stage_runner_fixture(tmp_path, "tag_filtering")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--inventory-plugin",
            "unknown:foo",
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 3
    report = _load_validate_report(tmp_path)
    assert report["valid"] is False
    assert report["errors"][0]["code"] == "configuration_error"


def test_validate_filters_by_phase_and_test_case_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate command applies phase and group filters before planning."""
    _stage_runner_fixture(tmp_path, "cli_filtering")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            "--scenario",
            "scenario-1",
            "--phase",
            "pre-change",
            "--test-case-group",
            "pre-checks",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert report["scenario_order"] == ["scenario-1"]
    assert report["phase_order"] == ["scenario-1.pre-change"]
    assert {case["test_id"] for case in report["test_cases"]} == {"1.0.0", "1.0.1"}


def test_validate_filters_by_test_id_and_exclude_tags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate command supports test-id and exclude-tags filters."""
    _stage_runner_fixture(tmp_path, "cli_filtering")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            "--test-id",
            "1.0.1",
            "--exclude-tags",
            "slow",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert report["phase_order"] == []
    assert report["test_cases"] == []


def test_validate_rejects_phase_filter_without_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase filtering requires an explicit scenario selection."""
    _stage_runner_fixture(tmp_path, "cli_filtering")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            "--phase",
            "pre-change",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 2
    normalized_output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "--phase requires --scenario" in normalized_output


def test_validate_rejects_invalid_test_id_pattern_as_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid --test-id-pattern regex is a usage error, not a traceback."""
    _stage_runner_fixture(tmp_path, "cli_filtering")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            "--test-id-pattern",
            "[",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 2
    normalized_output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "Invalid value for '--test-id-pattern'" in normalized_output
    assert "unterminated character set" in normalized_output


def test_validate_flags_conflicting_non_empty_targets_for_same_test_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate reports an error when one test ID resolves to distinct target sets."""
    _stage_runner_fixture(tmp_path, "target_selectors")
    plan = {
        "test_cases": {
            "1.0.0": {
                "title": "Shared test case",
                "job": "jobs/test_verify_targets.py",
            }
        },
        "test_case_groups": {
            "group-a": {"tests": ["1.0.0"], "target": {"devices": ["leaf-01"]}},
            "group-b": {
                "tests": ["1.0.0"],
                "target": {"devices": ["leaf-02", "spine-01"]},
            },
        },
        "scenarios": {
            "scenario-1": {
                "phases": {
                    "phase-1": {"test_case_groups": ["group-a"]},
                    "phase-2": {"test_case_groups": ["group-b"]},
                }
            }
        },
    }
    (tmp_path / "test_plan.yaml").write_text(yaml.safe_dump(plan), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 3
    report = _load_validate_report(tmp_path)
    assert report["valid"] is False
    assert [error["code"] for error in report["errors"]] == ["conflicting_test_targets"]
    message = report["errors"][0]["message"]
    assert "1.0.0" in message
    assert "scenario-1/phase-1/group-a" in message
    assert "['leaf-01']" in message
    assert "scenario-1/phase-2/group-b" in message
    assert "['leaf-02', 'spine-01']" in message


def test_validate_allows_identical_target_sets_for_same_test_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate passes when one test ID resolves to the same target set everywhere."""
    _stage_runner_fixture(tmp_path, "target_selectors")
    plan = {
        "test_cases": {
            "1.0.0": {
                "title": "Shared test case",
                "job": "jobs/test_verify_targets.py",
            }
        },
        "test_case_groups": {
            "group-a": {
                "tests": ["1.0.0"],
                "target": {"devices": ["leaf-01", "leaf-02"]},
            },
            "group-b": {
                "tests": ["1.0.0"],
                "target": {"devices": ["leaf-02", "leaf-01"]},
            },
        },
        "scenarios": {
            "scenario-1": {
                "phases": {
                    "phase-1": {"test_case_groups": ["group-a"]},
                    "phase-2": {"test_case_groups": ["group-b"]},
                }
            }
        },
    }
    (tmp_path / "test_plan.yaml").write_text(yaml.safe_dump(plan), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert report["valid"] is True
    assert report["errors"] == []


def test_validate_ignores_empty_target_placement_for_conflict_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty-target placement does not conflict with a non-empty placement."""
    _stage_runner_fixture(tmp_path, "target_selectors")
    plan = {
        "test_cases": {
            "1.0.0": {
                "title": "Shared test case",
                "job": "jobs/test_verify_targets.py",
            }
        },
        "test_case_groups": {
            "empty-group": {"tests": ["1.0.0"], "target": {"os": ["iosxe"]}},
            "valid-group": {"tests": ["1.0.0"], "target": {"devices": ["leaf-01"]}},
        },
        "scenarios": {
            "scenario-1": {
                "phases": {
                    "phase-1": {"test_case_groups": ["empty-group"]},
                    "phase-2": {"test_case_groups": ["valid-group"]},
                }
            }
        },
    }
    (tmp_path / "test_plan.yaml").write_text(yaml.safe_dump(plan), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert report["valid"] is True
    assert report["errors"] == []
    assert any(
        "has no matched targets" in warning["message"] for warning in report["warnings"]
    )


def test_validate_scenario_filter_ignores_broken_job_and_brokers_in_excluded_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Filtering by --scenario ignores jobs and brokers from excluded scenarios."""
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / "good_ssh.py").write_text(
        "from huginn import Context, ResultStatus, TestCase\n"
        "from huginn.enums import BrokerType\n"
        "class GoodSsh(TestCase):\n"
        "    required_brokers = {BrokerType.SSH}\n"
        "    async def setup(self, context: Context) -> None:\n"
        "        return None\n"
        "    async def test(self, context: Context) -> None:\n"
        "        context.results.add_result(ResultStatus.PASSED, 'ok')\n"
        "    async def cleanup(self, context: Context) -> None:\n"
        "        return None\n",
        encoding="utf-8",
    )
    (jobs_dir / "broken_import.py").write_text(
        "import not_installed_pkg\n",
        encoding="utf-8",
    )
    (jobs_dir / "bad_broker.py").write_text(
        "from huginn import Context, TestCase\n"
        "class BadBroker(TestCase):\n"
        "    required_brokers = {'unavailable_broker'}\n"
        "    async def setup(self, context: Context) -> None:\n"
        "        return None\n"
        "    async def test(self, context: Context) -> None:\n"
        "        return None\n"
        "    async def cleanup(self, context: Context) -> None:\n"
        "        return None\n",
        encoding="utf-8",
    )
    (tmp_path / "testbed.yaml").write_text(
        "devices:\n"
        "  leaf-01:\n"
        "    os: nxos\n"
        "    connections:\n"
        "      ssh:\n"
        "        protocol: ssh\n"
        "        host: 192.0.2.1\n",
        encoding="utf-8",
    )
    (tmp_path / "test_plan.yaml").write_text(
        "test_cases:\n"
        "  1.0.0:\n"
        "    title: Good SSH check\n"
        "    job: jobs/good_ssh.py\n"
        "  2.0.0:\n"
        "    title: Broken import check\n"
        "    job: jobs/broken_import.py\n"
        "  3.0.0:\n"
        "    title: Unavailable broker check\n"
        "    job: jobs/bad_broker.py\n"
        "test_case_groups:\n"
        "  s1-group:\n"
        "    tests: [1.0.0]\n"
        "  s2-group:\n"
        "    tests: [2.0.0, 3.0.0]\n"
        "scenarios:\n"
        "  s1:\n"
        "    phases:\n"
        "      p1:\n"
        "        test_case_groups: [s1-group]\n"
        "  s2:\n"
        "    phases:\n"
        "      p2:\n"
        "        test_case_groups: [s2-group]\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    filtered_result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            "--scenario",
            "s1",
        ],
        catch_exceptions=False,
    )

    assert filtered_result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert report["valid"] is True
    assert report["errors"] == []
    assert report["scenario_order"] == ["s1"]
    assert report["phase_order"] == ["s1.p1"]
    assert report["required_brokers"] == ["ssh"]
    assert [case["test_id"] for case in report["test_cases"]] == ["1.0.0"]

    unfiltered_result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            "--scenario",
            "s2",
        ],
        catch_exceptions=False,
    )
    assert unfiltered_result.exit_code == 3


def test_validate_phase_filter_ignores_broken_job_in_excluded_phase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Filtering by --phase ignores jobs and brokers from excluded phases."""
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / "good_ssh.py").write_text(
        "from huginn import Context, ResultStatus, TestCase\n"
        "from huginn.enums import BrokerType\n"
        "class GoodSsh(TestCase):\n"
        "    required_brokers = {BrokerType.SSH}\n"
        "    async def setup(self, context: Context) -> None:\n"
        "        return None\n"
        "    async def test(self, context: Context) -> None:\n"
        "        context.results.add_result(ResultStatus.PASSED, 'ok')\n"
        "    async def cleanup(self, context: Context) -> None:\n"
        "        return None\n",
        encoding="utf-8",
    )
    (jobs_dir / "netconf_job.py").write_text(
        "from huginn import Context, TestCase\n"
        "from huginn.enums import BrokerType\n"
        "class NetconfCheck(TestCase):\n"
        "    required_brokers = {BrokerType.NETCONF}\n"
        "    async def setup(self, context: Context) -> None:\n"
        "        return None\n"
        "    async def test(self, context: Context) -> None:\n"
        "        return None\n"
        "    async def cleanup(self, context: Context) -> None:\n"
        "        return None\n",
        encoding="utf-8",
    )
    (tmp_path / "testbed.yaml").write_text(
        "devices:\n"
        "  leaf-01:\n"
        "    os: nxos\n"
        "    connections:\n"
        "      ssh:\n"
        "        protocol: ssh\n"
        "        host: 192.0.2.1\n",
        encoding="utf-8",
    )
    (tmp_path / "test_plan.yaml").write_text(
        "test_cases:\n"
        "  1.0.0:\n"
        "    title: P1 SSH check\n"
        "    job: jobs/good_ssh.py\n"
        "  2.0.0:\n"
        "    title: P2 NETCONF check\n"
        "    job: jobs/netconf_job.py\n"
        "test_case_groups:\n"
        "  p1-group:\n"
        "    tests: [1.0.0]\n"
        "  p2-group:\n"
        "    tests: [2.0.0]\n"
        "scenarios:\n"
        "  s1:\n"
        "    phases:\n"
        "      p1:\n"
        "        test_case_groups: [p1-group]\n"
        "      p2:\n"
        "        test_case_groups: [p2-group]\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "validate",
            "--testbed",
            str(tmp_path / "testbed.yaml"),
            "--plan",
            str(tmp_path / "test_plan.yaml"),
            "--scenario",
            "s1",
            "--phase",
            "p1",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    report = _load_validate_report(tmp_path)
    assert report["valid"] is True
    assert report["phase_order"] == ["s1.p1"]
    assert report["required_brokers"] == ["ssh"]
    assert [case["test_id"] for case in report["test_cases"]] == ["1.0.0"]


def _stage_runner_fixture(tmp_path: Path, fixture_name: str) -> None:
    """Copy a first-slice fixture scenario into a temporary directory."""
    fixture_root = Path(__file__).resolve().parent / "fixtures" / "runner"
    source = fixture_root / fixture_name
    for source_path in source.rglob("*"):
        if source_path.is_dir():
            continue
        destination = tmp_path / source_path.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, destination)


def _load_validate_report(tmp_path: Path) -> dict[str, Any]:
    """Load generated validate report payload."""
    validate_reports = sorted((tmp_path / "results").glob("*-validate/validate.json"))
    assert validate_reports, "expected a validate.json artifact under results/"
    report_path = validate_reports[-1]
    return json.loads(report_path.read_text(encoding="utf-8"))
