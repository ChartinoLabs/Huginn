"""Plan settings and static comparisons across learning and testing."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import yaml
from typer.testing import CliRunner, Result

from huginn import Context, ExecutionMode, LearningTestCase, ResultStatus, runner
from huginn.cli import app
from huginn.loaders import ConfigurationError, load_test_plan
from huginn.plan_filtering import PlanFilterOptions, filter_test_plan
from huginn.volatile import VolatileLearningTestCase

from .conftest import first_test_case, load_report, stage_runner_fixture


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


@pytest.fixture
def plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use a fake broker and a single device."""
    stage_runner_fixture(tmp_path, "lost_applicability")
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "test_plan.yaml"
    path.write_text("""
test_cases:
  check: {title: Check, job: jobs/test_verify_feature.py, target: {devices: [leaf-01]}}
test_case_groups:
  outer: {groups: [middle]}
  middle: {groups: [inner]}
  inner: {tests: [check]}
scenarios:
  s: {phases: {p: {test_case_groups: [outer]}}}
""")
    return path


@pytest.mark.parametrize(
    ("root", "outer", "middle", "inner", "case", "expected"),
    [
        (None, None, None, None, None, False),
        (True, None, None, None, None, True),
        (True, False, None, None, None, False),
        (False, True, False, None, None, False),
        (True, None, True, False, None, False),
        (False, None, None, True, False, False),
        (False, None, None, False, True, True),
    ],
)
def test_resolution(
    plan: Path,
    root: bool | None,
    outer: bool | None,
    middle: bool | None,
    inner: bool | None,
    case: bool | None,
    expected: bool,
) -> None:
    """Apply the closest explicit override after filtering."""
    data = yaml.safe_load(plan.read_text())
    groups = data["test_case_groups"]
    for node, value in [
        (data, root),
        (groups["outer"], outer),
        (groups["middle"], middle),
        (groups["inner"], inner),
        (data["test_cases"]["check"], case),
    ]:
        if value is not None:
            node["fail_on_new"] = value
    plan.write_text(yaml.safe_dump(data))
    warnings = []
    loaded = filter_test_plan(
        load_test_plan(plan, unknown_keys=warnings),
        PlanFilterOptions(test_ids=["check"]),
    )
    assert not warnings
    assert (
        loaded.resolve_fail_on_new(loaded.test_case_groups["outer"], "check")
        is expected
    )


def test_paths_and_directory(plan: Path) -> None:
    """Keep disagreeing paths and merge the plan default only once."""
    data = yaml.safe_load(plan.read_text())
    groups = data["test_case_groups"]
    groups["outer"]["groups"].append("other")
    groups["other"] = {"tests": ["check"], "fail_on_new": True}
    groups["inner"]["fail_on_new"] = False
    data["scenarios"]["s"]["fail_on_new"] = True
    data["scenarios"]["s"]["phases"]["p"]["fail_on_new"] = True
    directory = plan.parent / "parts"
    directory.mkdir()
    (directory / "cases.yaml").write_text(yaml.safe_dump(data))
    (directory / "defaults.yaml").write_text("fail_on_new: false")
    warnings = []
    loaded = load_test_plan(directory, unknown_keys=warnings)
    assert len(warnings) == 2
    assert loaded.fail_on_new is False
    assert loaded.resolve_fail_on_new(loaded.test_case_groups["outer"], "check")
    (directory / "second.yaml").write_text("fail_on_new: true")
    with pytest.raises(ConfigurationError, match="Duplicate.*fail_on_new"):
        load_test_plan(directory)


@pytest.mark.parametrize(
    ("where", "value"), [("plan", None), ("group", 1), ("case", "false")]
)
def test_invalid(plan: Path, where: str, value: object) -> None:
    """Reject non-booleans even when the YAML value is null."""
    data = yaml.safe_load(plan.read_text())
    node = {
        "plan": data,
        "group": data["test_case_groups"]["inner"],
        "case": data["test_cases"]["check"],
    }[where]
    node["fail_on_new"] = value
    plan.write_text(yaml.safe_dump(data))
    with pytest.raises(ConfigurationError, match="fail_on_new"):
        load_test_plan(plan)


class _Static(LearningTestCase):
    supports_fail_on_new = True
    entries: list[str] = []
    DESCRIPTION = "{{ parameters.keys() | join(',') }}"

    async def gather_state(self, context: Context) -> dict:
        if not self.entries:
            if context.mode == ExecutionMode.LEARNING:
                context.results.add_result(
                    ResultStatus.NOT_APPLICABLE, "leaf-01: empty"
                )
            return {"devices": {}}
        return {"devices": {"leaf-01": self.entries}}

    async def compare_state(
        self, *, expected: dict[str, Any], current: dict[str, Any], context: Context
    ) -> None:
        assert list(expected) == ["devices"]
        assert list(current["devices"]) == [d.name for d in context.targets]
        for name, entries in current["devices"].items():
            if name not in expected["devices"]:
                context.results.add_result(ResultStatus.FAILED, "missing baseline")
                continue
            context.results.add_result(ResultStatus.PASSED, "matched")
            self.report_new_entries(
                context, name, sorted(set(entries) - set(expected["devices"][name]))
            )


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_run(
    plan: Path, monkeypatch: pytest.MonkeyPatch, strict: bool, empty: bool
) -> None:
    """Learn, change policy and add entries through the runner."""
    monkeypatch.setattr(runner, "load_test_case_class", Mock(return_value=_Static))
    monkeypatch.setattr(_Static, "entries", [] if empty else ["old"])
    assert _run("learning").exit_code == 0
    params = json.loads(Path("parameters/check.json").read_text())
    assert "fail_on_new" not in params
    if empty:
        assert params == {"devices": {}, "devices_without_data": ["leaf-01"]}
    plan.write_text(f"fail_on_new: {str(strict).lower()}\n" + plan.read_text())
    _Static.entries.extend(f"new{i}" for i in range(12))
    result = _run("testing")
    assert result.exit_code == int(strict), result.stdout
    case = first_test_case(load_report(plan.parent))
    assert case["status"] == ("failed" if strict else "passed")
    assert case["metadata_sections"][0]["content"] == "devices"
    checks = case["checks"]
    if empty:
        assert len(checks) == 1
        assert "baseline had no data" in checks[0]["message"]
        assert ("not checked" in checks[0]["message"]) is not strict
    elif strict:
        assert len([c for c in checks if c["status"] == "failed"]) == 12
    else:
        (info,) = [c["message"] for c in checks if c["status"] == "info"]
        assert "12" in info and "new0" in info and "new9" not in info


@pytest.mark.parametrize("legacy", [False, True])
def test_empty_or_legacy(
    plan: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    """Distinguish an empty baseline from an unknown device."""
    monkeypatch.setattr(runner, "load_test_case_class", Mock(return_value=_Static))
    assert _run("learning").exit_code == 0
    if legacy:
        Path("parameters/check.json").write_text('{"devices":{}}')
        monkeypatch.setattr(_Static, "entries", ["first"])
    _run("testing")
    case = first_test_case(load_report(plan.parent))
    assert case["status"] == ("failed" if legacy else "not_applicable")


def test_warning(plan: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Group unsupported cases in one warning, including volatile jobs."""

    class Volatile(VolatileLearningTestCase):
        SERIES_PREFIX = "example"
        supports_fail_on_new = True

    assert not Volatile.supports_fail_on_new
    data = yaml.safe_load(plan.read_text())
    data["fail_on_new"] = True
    data["test_cases"]["second"] = {"title": "Second", "job": "second.py"}
    data["test_case_groups"]["outer"]["tests"] = ["second"]
    plan.write_text(yaml.safe_dump(data))
    warning = Mock()
    monkeypatch.setattr(runner, "log_warning", warning)
    monkeypatch.setattr(
        runner, "load_test_case_class", Mock(side_effect=[LearningTestCase, Volatile])
    )
    runner._plan_executions(
        mode=ExecutionMode.TESTING,
        test_plan=load_test_plan(plan),
        project_root=plan.parent,
        output=None,
    )
    warning.assert_called_once()
    assert all(s in str(warning.call_args) for s in ("fail_on_new", "check", "second"))
