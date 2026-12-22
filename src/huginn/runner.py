"""Minimal end-to-end test plan runner for first implementation slice."""

import asyncio
import copy
import traceback
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from time import perf_counter

from huginn.context import Context
from huginn.enums import (
    BlockKind,
    BrokerType,
    ErrorCode,
    ExecutionMode,
    ResultStatus,
    SkipKind,
)
from huginn.hooks import HookDispatcher
from huginn.inventory_plugins import (
    InventoryPluginError,
    resolve_inventory_testbed,
)
from huginn.jobs import JobLoadError, load_test_case_class
from huginn.loaders import ConfigurationError, load_plan_data_model, load_test_plan
from huginn.logging_helpers import log_debug, log_info, log_warning
from huginn.models import (
    CheckResult,
    CommandExecution,
    Device,
    ExecutedPhase,
    ExecutedScenario,
    ExecutedTestCase,
    ExecutedTestCaseGroup,
    Phase,
    RunAbort,
    RunResult,
    RunSummary,
    Scenario,
    TargetDefinition,
    Testbed,
    TestCaseDefinition,
    TestCaseGroup,
    TestPlan,
)
from huginn.output import Output, ProgressContext
from huginn.output_renderers import (
    format_duration,
    format_phase_tally_line,
    format_run_header,
    format_test_result_line,
)
from huginn.parameters import ParameterManager
from huginn.plan_filtering import PlanFilterOptions, filter_test_plan
from huginn.plugin_registry import PluginRegistry
from huginn.reporting.html import write_standard_html_report
from huginn.reporting.protocol import ReportRenderError
from huginn.result_store import ResultWriteError, create_run_dir, write_run_result
from huginn.results import ResultCollector
from huginn.run_hooks import RunHooks
from huginn.runtime_broker import (
    ConnectFailure,
    ConnectTargetsError,
    RuntimeBroker,
    RuntimeBrokerError,
    disconnect_runtime_broker,
    format_connect_failures,
    normalize_broker_key,
)
from huginn.testcase import LearningTestCase, TestCase
from huginn.unknown_keys import UnknownKeyWarning, emit_unknown_key_warnings


class RunExecutionError(RuntimeError):
    """Raised when inputs cannot be loaded or jobs cannot be resolved."""

    def __init__(
        self,
        message: str,
        code: ErrorCode,
        *,
        traceback_text: str | None = None,
    ) -> None:
        """Initialize structured run execution error."""
        super().__init__(message)
        self.code = code
        self.traceback_text = traceback_text


@dataclass(frozen=True)
class PlannedExecution:
    """Validation plan for a single test case execution."""

    test_case_class: type[TestCase] | None
    required_brokers: set[str]
    planning_error: str | None
    planning_error_traceback: str | None = None
    skip_reason: str | None = None
    skip_kind: SkipKind | None = None


# Phase statuses that block the phases depending on them.
_BLOCKING_STATUSES = frozenset(
    {
        ResultStatus.FAILED.value,
        ResultStatus.ERRORED.value,
        ResultStatus.LOST_APPLICABILITY.value,
    }
)


@dataclass(frozen=True)
class _PhaseBlock:
    """Why a phase is blocked, and which kind of block it is."""

    reason: str
    kind: BlockKind


@dataclass(frozen=True)
class _LearningCacheEntry:
    """Cached learning-mode execution scoped to its resolved target device set."""

    target_names: frozenset[str]
    task: asyncio.Task[ExecutedTestCase]


_LearningExecutionCache = dict[str, _LearningCacheEntry]


async def run_test_plan(
    *,
    mode: ExecutionMode,
    testbed_path: Path | None,
    inventory_plugin: str | None,
    plan_path: Path,
    filters: PlanFilterOptions,
    project_root: Path,
    parameters_dir: Path,
    results_dir: Path,
    output_dir: Path | None = None,
    output: Output | None = None,
    broker_factory: Callable[[], RuntimeBroker] | None = None,
    registry: PluginRegistry | None = None,
    data_model_path: Path | None = None,
    unknown_key_warnings: bool = True,
) -> RunResult:
    """Execute a minimal test plan and persist run artifacts.

    Unless `unknown_key_warnings` is false, each key in the testbed or test
    plan that the loaders do not read is printed as a warning through `output`.

    Hook plugins are resolved once from `registry` and receive every lifecycle
    event from `run_start`, after planning, to `run_end`, which also fires
    when the run stops with an error. See `huginn.run_hooks`. A hook that
    returns `HookAbort` stops the run early: nothing new starts, every test
    case that has not started is recorded BLOCKED, and results are written
    as usual with the abort in `RunResult.aborted`.
    """
    run_started = perf_counter()
    started_at = datetime.now().astimezone()

    run_dir = create_run_dir(results_dir, mode=mode)
    if output_dir is None:
        output_dir = run_dir / "artifacts"
    output_dir.mkdir(parents=True, exist_ok=True)
    log_info(
        output,
        "Run starting",
        mode=mode.value,
        plan=plan_path,
        testbed=testbed_path,
        inventory_plugin=inventory_plugin,
    )
    _emit_legacy_status(output, "Loading inventory and test plan")
    load_started = perf_counter()
    unknown_keys: list[UnknownKeyWarning] | None = [] if unknown_key_warnings else None
    try:
        testbed = await resolve_inventory_testbed(
            testbed_path=testbed_path,
            inventory_plugin=inventory_plugin,
            project_root=project_root,
            registry=registry,
            unknown_keys=unknown_keys,
        )
        loaded_plan = load_test_plan(plan_path, unknown_keys=unknown_keys)
        data_model = load_plan_data_model(
            plan_path=plan_path,
            test_plan=loaded_plan,
            override=data_model_path,
        )
        test_plan = filter_test_plan(loaded_plan, filters)
        log_debug(
            output,
            "Configuration loaded",
            devices=len(testbed.devices),
            scenarios=len(test_plan.scenarios),
            phases=sum(
                len(scenario.phases) for scenario in test_plan.scenarios.values()
            ),
            groups=len(test_plan.test_case_groups),
            test_cases=len(test_plan.test_cases),
        )
    except ConfigurationError:
        raise
    except InventoryPluginError as error:
        raise RunExecutionError(
            str(error),
            code=ErrorCode.CONFIGURATION_ERROR,
            traceback_text=traceback.format_exc(),
        ) from error
    finally:
        emit_unknown_key_warnings(output, unknown_keys)
    _emit_legacy_status(
        output,
        f"Loaded inventory and test plan in {_format_elapsed(load_started)}",
    )

    _emit_legacy_status(output, "Planning test execution")
    planning_started = perf_counter()
    planned_executions = _plan_executions(
        mode=mode,
        test_plan=test_plan,
        project_root=project_root,
        output=output,
    )
    planned_brokers = _collect_planned_brokers(planned_executions)
    planning_errors = sum(
        1 for execution in planned_executions.values() if execution.planning_error
    )
    log_info(
        output,
        "Execution planning complete",
        planned_test_cases=len(planned_executions),
        planning_errors=planning_errors,
        required_brokers=sorted(planned_brokers),
    )
    _emit_legacy_status(
        output,
        (
            "Planned test execution in "
            f"{_format_elapsed(planning_started)} "
            f"(tests={len(planned_executions)} errors={planning_errors})"
        ),
    )
    _emit_execution_order(output, test_plan)
    _emit_run_header(
        output=output,
        mode=mode,
        test_plan=test_plan,
        plan_path=plan_path,
        testbed=testbed,
    )
    hooks = _build_run_hooks(registry=registry, mode=mode, output=output)
    await hooks.run_start(plan_path=plan_path, test_plan=test_plan)
    try:
        result = await _execute_and_persist(
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            planned_brokers=planned_brokers,
            run_dir=run_dir,
            project_root=project_root,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            started_at=started_at,
            broker_factory=broker_factory,
            registry=registry,
            output=output,
            hooks=hooks,
        )
    except Exception as error:
        await hooks.run_end(run_dir=run_dir, error=str(error))
        raise
    await hooks.run_end(run_dir=run_dir, result=result)
    _emit_legacy_status(output, f"Run completed in {_format_elapsed(run_started)}")
    return result


def _build_run_hooks(
    *,
    registry: PluginRegistry | None,
    mode: ExecutionMode,
    output: Output | None,
) -> RunHooks:
    """Resolve the run's hook plugins once and bind them to a dispatcher."""
    plugins = registry.resolve_hooks() if registry is not None else []
    if plugins:
        log_info(
            output,
            "Hook plugins active",
            hooks=sorted(plugin.name for plugin in plugins),
        )
    return RunHooks(HookDispatcher(plugins, output=output), mode=mode, output=output)


async def _execute_and_persist(
    *,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    planned_brokers: set[str],
    run_dir: Path,
    project_root: Path,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    started_at: datetime,
    broker_factory: Callable[[], RuntimeBroker] | None,
    registry: PluginRegistry | None,
    output: Output | None,
    hooks: RunHooks,
) -> RunResult:
    """Connect, execute every scenario, disconnect, and write the results.

    When a hook aborted the run at `run_start`, no broker is created and no
    device is connected: every test case is recorded BLOCKED.
    """
    if hooks.aborted is not None:
        executed_scenarios = [
            _build_aborted_scenario(scenario, test_plan, hooks.aborted, output)
            for scenario in test_plan.scenarios.values()
        ]
    else:
        executed_scenarios = await _execute_with_broker(
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            planned_brokers=planned_brokers,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            broker_factory=broker_factory,
            registry=registry,
            output=output,
            hooks=hooks,
        )

    summary = _build_summary(executed_scenarios, aborted=hooks.aborted)
    completed_at = datetime.now().astimezone()
    result = RunResult(
        summary=summary,
        scenarios=executed_scenarios,
        mode=mode.value,
        started_at=started_at.isoformat(timespec="seconds"),
        completed_at=completed_at.isoformat(timespec="seconds"),
        elapsed_seconds=completed_at.timestamp() - started_at.timestamp(),
        aborted=hooks.aborted,
    )
    await _persist_and_report(
        result=result,
        run_dir=run_dir,
        mode=mode,
        project_root=project_root,
        registry=registry,
        output=output,
    )
    return result


async def _execute_with_broker(
    *,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    planned_brokers: set[str],
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    broker_factory: Callable[[], RuntimeBroker] | None,
    registry: PluginRegistry | None,
    output: Output | None,
    hooks: RunHooks,
) -> list[ExecutedScenario]:
    """Connect the runtime broker, execute every scenario, and disconnect."""
    runtime_broker = _create_broker(
        broker_factory=broker_factory,
        required_brokers=planned_brokers,
        registry=registry,
    )

    try:
        _emit_legacy_status(output, "Priming runtime connections")
        priming_started = perf_counter()
        await _prime_runtime_connections(
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=runtime_broker,
            output=output,
        )
        _emit_legacy_status(
            output,
            f"Primed runtime connections in {_format_elapsed(priming_started)}",
        )

        _emit_legacy_status(output, "Executing scenarios and phases")
        execution_started = perf_counter()
        executed_scenarios = await _execute_scenarios_with_progress(
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=runtime_broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            output=output,
            hooks=hooks,
        )
        _emit_legacy_status(
            output,
            f"Finished all scenario execution in {_format_elapsed(execution_started)}",
        )
    finally:
        log_debug(output, "Run teardown starting")
        await disconnect_runtime_broker(runtime_broker)
    return executed_scenarios


async def _persist_and_report(
    *,
    result: RunResult,
    run_dir: Path,
    mode: ExecutionMode,
    project_root: Path,
    registry: PluginRegistry | None,
    output: Output | None,
) -> None:
    """Write run artifacts to disk and invoke reporter plugins."""
    try:
        run_files = write_run_result(result=result, run_dir=run_dir, mode=mode)
        dashboard_path = await _run_reporters(
            result=result,
            run_dir=run_files.run_dir,
            reports_dir=project_root / "reports",
            test_case_result_paths=run_files.test_case_paths,
            registry=registry,
        )
    except (ResultWriteError, ReportRenderError) as error:
        raise RunExecutionError(
            str(error),
            code=ErrorCode.CONFIGURATION_ERROR,
            traceback_text=traceback.format_exc(),
        ) from error
    log_info(
        output,
        "Run completed",
        status=result.summary.status,
        total=result.summary.total,
        passed=result.summary.passed,
        failed=result.summary.failed,
        errored=result.summary.errored,
        not_applicable=result.summary.not_applicable,
        lost_applicability=result.summary.lost_applicability,
        skipped=result.summary.skipped,
        blocked=result.summary.blocked,
    )
    result.run_dir = run_files.run_dir
    result.report_path = dashboard_path
    if dashboard_path is not None:
        log_info(output, "Report written", path=str(dashboard_path))
        _emit_legacy_status(output, f"Report written to {dashboard_path}")


async def _run_reporters(
    *,
    result: RunResult,
    run_dir: Path,
    reports_dir: Path,
    test_case_result_paths: dict[str, str],
    registry: PluginRegistry | None,
) -> Path | None:
    """Invoke all active reporter plugins and return the primary report path."""
    if registry is not None:
        reporters = registry.resolve_reporters()
    else:
        reporters = None

    if reporters is not None and len(reporters) == 0:
        return None

    if reporters is not None:
        primary_path: Path | None = None
        for reporter in reporters:
            config = registry.get_plugin_config(reporter.name) if registry else {}
            report_path = await reporter.generate_report(
                result=result,
                run_dir=run_dir,
                reports_dir=reports_dir,
                test_case_result_paths=test_case_result_paths,
                config=config,
            )
            if primary_path is None and report_path is not None:
                primary_path = report_path
        return primary_path

    return write_standard_html_report(
        result=result,
        reports_dir=reports_dir,
        results_run_dir=run_dir,
        test_case_result_paths=test_case_result_paths,
    )


async def _execute_scenarios_with_progress(
    *,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    output: Output | None,
    hooks: RunHooks,
) -> list[ExecutedScenario]:
    """Run scenarios inside a progress context when modern output is active."""
    total_tests = _count_plan_tests(test_plan)
    if output is None or output.legacy_output or total_tests == 0:
        return await _execute_scenarios(
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            output=output,
            hooks=hooks,
        )
    with output.progress(
        "Running tests",
        total=total_tests,
        emit_plain_milestones=False,
    ):
        return await _execute_scenarios(
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            output=output,
            hooks=hooks,
        )


async def _execute_scenarios(
    *,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    output: Output | None,
    hooks: RunHooks,
) -> list[ExecutedScenario]:
    """Execute scenarios and their phases in declared order."""
    log_debug(
        output,
        "Executing scenarios",
        scenario_count=len(test_plan.scenarios),
    )
    executed_scenarios: list[ExecutedScenario] = []
    learning_execution_cache: _LearningExecutionCache | None = None
    if mode == ExecutionMode.LEARNING:
        learning_execution_cache = {}
    for scenario in test_plan.scenarios.values():
        if hooks.aborted is not None:
            executed_scenarios.append(
                _build_aborted_scenario(scenario, test_plan, hooks.aborted, output)
            )
            continue
        _emit_legacy_status(output, f"Starting scenario: {scenario.identifier}")
        await hooks.scenario_start(scenario)
        executed_scenario = await _execute_scenario(
            scenario=scenario,
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            learning_execution_cache=learning_execution_cache,
            output=output,
            hooks=hooks,
        )
        await hooks.scenario_end(scenario.identifier, executed_scenario.status)
        executed_scenarios.append(executed_scenario)
    return executed_scenarios


async def _execute_scenario(
    *,
    scenario: Scenario,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> ExecutedScenario:
    """Execute one scenario's phases one at a time in dependency order.

    A phase that ends FAILED or ERRORED blocks only the phases that depend on
    it, directly or through a chain of ``depends_on``. So does a phase with a
    test case skipped because it cannot run in learning mode. Independent
    phases still run.
    """
    log_debug(
        output,
        "Executing scenario phases",
        scenario=scenario.identifier,
        phase_count=len(scenario.phases),
    )
    phase_results: dict[str, ExecutedPhase] = {}
    blocks: dict[str, _PhaseBlock] = {}
    pending = set(scenario.phases.keys())

    while pending:
        phase_name = _select_next_phase_name(scenario, pending, phase_results)
        if phase_name is None:
            _raise_unresolved_scenario_dependencies(scenario.identifier, pending)
            return ExecutedScenario(
                identifier=scenario.identifier,
                status=ResultStatus.ERRORED.value,
                name=scenario.name,
                description=scenario.description,
            )

        phase = scenario.phases[phase_name]
        block = _abort_block(hooks) or _dependency_block(
            scenario, phase, phase_results, blocks
        )
        if block is not None:
            blocks[phase_name] = block
        elif not phase.preserve_cache:
            broker.clear_cache()
        phase_started = perf_counter()
        executed_phase = await _execute_ready_phase(
            scenario_name=scenario.identifier,
            phase=phase,
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            learning_execution_cache=learning_execution_cache,
            output=output,
            hooks=hooks,
            block=block,
        )
        phase_elapsed = perf_counter() - phase_started
        _record_phase_result(
            scenario_name=scenario.identifier,
            phase_name=phase_name,
            executed_phase=executed_phase,
            phase_results=phase_results,
            pending=pending,
            output=output,
            elapsed=phase_elapsed,
        )

    executed_phases = [phase_results[name] for name in scenario.phases]
    return ExecutedScenario(
        identifier=scenario.identifier,
        status=_derive_scenario_status(executed_phases).value,
        name=scenario.name,
        description=scenario.description,
        phases=executed_phases,
    )


def _select_next_phase_name(
    scenario: Scenario,
    pending: set[str],
    phase_results: dict[str, ExecutedPhase],
) -> str | None:
    """Return the next phase whose dependencies are satisfied."""
    for phase_name, phase in scenario.phases.items():
        if phase_name not in pending:
            continue
        if all(dep in phase_results for dep in phase.depends_on):
            return phase_name
    return None


async def _execute_ready_phase(
    *,
    scenario_name: str,
    phase: Phase,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
    block: _PhaseBlock | None,
) -> ExecutedPhase:
    """Execute one dependency-ready phase, or block it when a block is given.

    A blocked phase dispatches no hook events. Otherwise ``phase_start`` is
    dispatched first, and ``phase_end`` after the phase finishes or after a
    hook skipped it. A hook that aborts the run on ``phase_start`` blocks the
    phase, and this takes precedence over any hook's skip.
    """
    if block is not None:
        return _build_dependency_blocked_phase(
            scenario_name=scenario_name,
            phase=phase,
            test_plan=test_plan,
            block=block,
            output=output,
        )

    skip_reasons = await hooks.phase_start(scenario_name, phase)
    abort_block = _abort_block(hooks)
    if abort_block is not None:
        executed_phase = _build_dependency_blocked_phase(
            scenario_name=scenario_name,
            phase=phase,
            test_plan=test_plan,
            block=abort_block,
            output=output,
        )
    elif skip_reasons:
        executed_phase = _build_hook_skipped_phase(
            scenario_name=scenario_name,
            phase=phase,
            test_plan=test_plan,
            reasons=skip_reasons,
            output=output,
        )
    else:
        executed_phase = await _run_phase(
            scenario_name=scenario_name,
            phase=phase,
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            learning_execution_cache=learning_execution_cache,
            output=output,
            hooks=hooks,
        )
    await hooks.phase_end(scenario_name, executed_phase)
    return executed_phase


async def _run_phase(
    *,
    scenario_name: str,
    phase: Phase,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> ExecutedPhase:
    """Execute one phase that is neither blocked nor skipped by a hook."""
    _emit_legacy_status(output, f"  Starting phase: {phase.identifier}")
    if output is not None and output.active_progress is not None:
        output.active_progress.start_phase(
            f"{scenario_name} / {phase.identifier}",
            total=_count_phase_tests(phase, test_plan),
        )
    executed_phase = await _execute_phase(
        scenario_name=scenario_name,
        phase=phase,
        mode=mode,
        testbed=testbed,
        test_plan=test_plan,
        planned_executions=planned_executions,
        broker=broker,
        parameters_dir=parameters_dir,
        output_dir=output_dir,
        data_model=data_model,
        learning_execution_cache=learning_execution_cache,
        output=output,
        hooks=hooks,
    )
    log_info(
        output,
        "Phase finished",
        scenario=scenario_name,
        phase=phase.identifier,
        status=executed_phase.status,
    )
    return executed_phase


def _build_dependency_blocked_phase(
    *,
    scenario_name: str,
    phase: Phase,
    test_plan: TestPlan,
    block: _PhaseBlock,
    output: Output | None,
) -> ExecutedPhase:
    """Build a blocked phase after a dependency or a hook abort blocks it."""
    cause = (
        "run aborted by hook"
        if block.kind == BlockKind.HOOK_ABORT
        else "blocked by dependencies"
    )
    _emit_legacy_status(output, f"Skipping phase: {phase.identifier} ({cause})")
    log_info(
        output,
        "Phase blocked",
        scenario=scenario_name,
        phase=phase.identifier,
        depends_on=phase.depends_on,
        reason=block.reason,
    )
    executed = _build_blocked_phase(
        scenario_name=scenario_name,
        phase=phase,
        test_plan=test_plan,
        block=block,
    )
    if output is not None and output.active_progress is not None:
        output.active_progress.advance(
            _count_phase_tests(phase, test_plan),
            outcome=ResultStatus.BLOCKED.value,
        )
    return executed


def _record_phase_result(
    *,
    scenario_name: str,
    phase_name: str,
    executed_phase: ExecutedPhase,
    phase_results: dict[str, ExecutedPhase],
    pending: set[str],
    output: Output | None,
    elapsed: float,
) -> None:
    """Store a phase result and emit its rollup."""
    executed_phase.elapsed_seconds = elapsed
    if output is not None and output.active_progress is not None:
        output.active_progress.finish_phase()
    _emit_phase_rollup(output, scenario_name, executed_phase, elapsed)
    phase_results[phase_name] = executed_phase
    pending.remove(phase_name)


def _raise_unresolved_scenario_dependencies(
    scenario_name: str,
    pending: set[str],
) -> None:
    """Raise when a scenario's phase graph can no longer progress."""
    unresolved = sorted(pending)
    raise RunExecutionError(
        (
            "Unable to resolve phase dependencies in scenario "
            f"'{scenario_name}' for: {unresolved}"
        ),
        code=ErrorCode.VALIDATION_ERROR,
    )


def _dependency_block(
    scenario: Scenario,
    phase: Phase,
    phase_results: dict[str, ExecutedPhase],
    blocks: dict[str, _PhaseBlock],
) -> _PhaseBlock | None:
    """Return why a phase is blocked by its dependencies, or None to run it.

    A FAILED, ERRORED or LOST_APPLICABILITY dependency blocks the phase. So
    does a dependency with any test case skipped because it cannot run in
    learning mode, because the dependency's intended effect, such as a
    change, did not happen. A BLOCKED
    dependency passes on its own block, so the reason always names the phase
    where blocking started. Other SKIPPED and NOT_APPLICABLE outcomes do not
    block. When several dependencies block, a failure takes precedence over a
    phase that was not run in learning mode, so the failure still fails the
    run.
    """
    found = [
        block
        for dependency in phase.depends_on
        if (
            block := _block_from_dependency(scenario, dependency, phase_results, blocks)
        )
        is not None
    ]
    for block in found:
        if block.kind == BlockKind.DEPENDENCY_FAILED:
            return block
    return found[0] if found else None


def _block_from_dependency(
    scenario: Scenario,
    dependency: str,
    phase_results: dict[str, ExecutedPhase],
    blocks: dict[str, _PhaseBlock],
) -> _PhaseBlock | None:
    """Return the block one finished dependency imposes, or None."""
    if dependency in blocks:
        return blocks[dependency]
    result = phase_results[dependency]
    identifier = scenario.phases[dependency].identifier
    if result.status in _BLOCKING_STATUSES:
        outcome = result.status.replace("_", " ")
        return _PhaseBlock(
            reason=f"Blocked because phase '{identifier}' {outcome}",
            kind=BlockKind.DEPENDENCY_FAILED,
        )
    if _phase_has_learning_mode_skip(result):
        return _PhaseBlock(
            reason=f"Blocked because phase '{identifier}' was not run in learning mode",
            kind=BlockKind.DEPENDENCY_NOT_LEARNED,
        )
    return None


def _phase_has_learning_mode_skip(phase: ExecutedPhase) -> bool:
    """Return True when any test case in the phase was skipped by learning mode."""
    return any(
        test_case.skip_kind == SkipKind.LEARNING_MODE_UNSUPPORTED.value
        for group in phase.test_case_groups
        for test_case in group.test_cases
    )


async def _execute_phase(
    *,
    scenario_name: str,
    phase: Phase,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> ExecutedPhase:
    """Execute all groups and test cases for a phase."""
    log_debug(
        output,
        "Phase execution starting",
        phase=phase.identifier,
        mode=mode.value,
        group_count=len(phase.test_case_groups),
        strategy=phase.strategy.mode,
        maximum=phase.strategy.maximum,
    )
    if phase.strategy.mode == "serial":
        executed_groups = await _execute_phase_groups_serial(
            scenario_name=scenario_name,
            phase=phase,
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            learning_execution_cache=learning_execution_cache,
            output=output,
            hooks=hooks,
        )
    else:
        executed_groups = await _execute_phase_groups_parallel(
            scenario_name=scenario_name,
            phase=phase,
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            learning_execution_cache=learning_execution_cache,
            output=output,
            hooks=hooks,
        )

    phase_status = _derive_phase_status(executed_groups)
    return ExecutedPhase(
        identifier=phase.identifier,
        status=phase_status.value,
        name=phase.name,
        description=phase.description,
        test_case_groups=executed_groups,
    )


async def _execute_phase_groups_serial(
    *,
    scenario_name: str,
    phase: Phase,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> list[ExecutedTestCaseGroup]:
    """Execute test case groups in phase order, one at a time."""
    executed_groups: list[ExecutedTestCaseGroup] = []
    for group_name in phase.test_case_groups:
        executed_groups.append(
            await _execute_group(
                scenario_name=scenario_name,
                phase=phase,
                group_name=group_name,
                mode=mode,
                testbed=testbed,
                test_plan=test_plan,
                planned_executions=planned_executions,
                broker=broker,
                parameters_dir=parameters_dir,
                output_dir=output_dir,
                data_model=data_model,
                learning_execution_cache=learning_execution_cache,
                output=output,
                hooks=hooks,
            )
        )
    return executed_groups


async def _execute_phase_groups_parallel(
    *,
    scenario_name: str,
    phase: Phase,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> list[ExecutedTestCaseGroup]:
    """Execute test case groups in parallel with optional max concurrency."""
    semaphore = _build_parallel_semaphore(phase.strategy.maximum)
    tasks: list[asyncio.Task[tuple[int, ExecutedTestCaseGroup]]] = []

    for index, group_name in enumerate(phase.test_case_groups):
        tasks.append(
            asyncio.create_task(
                _execute_group_with_optional_semaphore(
                    index=index,
                    semaphore=semaphore,
                    scenario_name=scenario_name,
                    phase=phase,
                    group_name=group_name,
                    mode=mode,
                    testbed=testbed,
                    test_plan=test_plan,
                    planned_executions=planned_executions,
                    broker=broker,
                    parameters_dir=parameters_dir,
                    output_dir=output_dir,
                    data_model=data_model,
                    learning_execution_cache=learning_execution_cache,
                    output=output,
                    hooks=hooks,
                )
            )
        )

    indexed_groups = await asyncio.gather(*tasks)
    indexed_groups.sort(key=lambda item: item[0])
    return [group for _, group in indexed_groups]


async def _execute_group_with_optional_semaphore(
    *,
    index: int,
    semaphore: asyncio.Semaphore | None,
    scenario_name: str,
    phase: Phase,
    group_name: str,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> tuple[int, ExecutedTestCaseGroup]:
    """Execute one group with optional phase-level concurrency limiting."""
    if semaphore is None:
        return (
            index,
            await _execute_group(
                scenario_name=scenario_name,
                phase=phase,
                group_name=group_name,
                mode=mode,
                testbed=testbed,
                test_plan=test_plan,
                planned_executions=planned_executions,
                broker=broker,
                parameters_dir=parameters_dir,
                output_dir=output_dir,
                data_model=data_model,
                learning_execution_cache=learning_execution_cache,
                output=output,
                hooks=hooks,
            ),
        )

    async with semaphore:
        return (
            index,
            await _execute_group(
                scenario_name=scenario_name,
                phase=phase,
                group_name=group_name,
                mode=mode,
                testbed=testbed,
                test_plan=test_plan,
                planned_executions=planned_executions,
                broker=broker,
                parameters_dir=parameters_dir,
                output_dir=output_dir,
                data_model=data_model,
                learning_execution_cache=learning_execution_cache,
                output=output,
                hooks=hooks,
            ),
        )


async def _execute_group(
    *,
    scenario_name: str,
    phase: Phase,
    group_name: str,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> ExecutedTestCaseGroup:
    """Execute one group, dispatching ``group_start`` and ``group_end`` around it.

    When a hook skips the group on ``group_start``, every test case in it is
    recorded SKIPPED and ``group_end`` still fires. When the run is aborted,
    before or on ``group_start``, every test case is recorded BLOCKED instead,
    and only a group whose ``group_start`` fired dispatches ``group_end``.
    """
    group = test_plan.test_case_groups[group_name]
    abort_block = _abort_block(hooks)
    if abort_block is not None:
        return _build_blocked_group(
            scenario_name, phase.identifier, group, test_plan, abort_block
        )
    skip_reasons = await hooks.group_start(scenario_name, phase.identifier, group)
    abort_block = _abort_block(hooks)
    if abort_block is not None:
        executed_group = _build_blocked_group(
            scenario_name, phase.identifier, group, test_plan, abort_block
        )
    elif skip_reasons:
        reason = _hook_skip_reason(skip_reasons)
        _emit_legacy_status(output, f"Skipping group: {group.identifier} ({reason})")
        log_info(
            output,
            "Group skipped by hook",
            scenario=scenario_name,
            phase=phase.identifier,
            group=group.identifier,
            reason=reason,
        )
        executed_group = _hook_skipped_group(
            scenario_name=scenario_name,
            phase_name=phase.identifier,
            group=group,
            test_plan=test_plan,
            reason=reason,
        )
        if output is not None and output.active_progress is not None:
            output.active_progress.advance_phase(
                len(group.tests),
                outcome=ResultStatus.SKIPPED.value,
            )
    else:
        executed_group = await _run_group(
            scenario_name=scenario_name,
            phase=phase,
            group=group,
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            learning_execution_cache=learning_execution_cache,
            output=output,
            hooks=hooks,
        )
    await hooks.group_end(scenario_name, phase.identifier, executed_group)
    return executed_group


async def _run_group(
    *,
    scenario_name: str,
    phase: Phase,
    group: TestCaseGroup,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> ExecutedTestCaseGroup:
    """Execute one group's test cases using its configured strategy."""
    log_debug(
        output,
        "Group execution starting",
        phase=phase.identifier,
        group=group.identifier,
        test_count=len(group.tests),
        strategy=group.strategy.mode,
        maximum=group.strategy.maximum,
    )

    if group.strategy.mode == "serial":
        executed_tests = await _execute_group_tests_serial(
            scenario_name=scenario_name,
            phase=phase,
            group=group,
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            learning_execution_cache=learning_execution_cache,
            output=output,
            hooks=hooks,
        )
    else:
        executed_tests = await _execute_group_tests_parallel(
            scenario_name=scenario_name,
            phase=phase,
            group=group,
            mode=mode,
            testbed=testbed,
            test_plan=test_plan,
            planned_executions=planned_executions,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            learning_execution_cache=learning_execution_cache,
            output=output,
            hooks=hooks,
        )

    group_status = _derive_group_status(executed_tests)
    log_debug(
        output,
        "Group execution finished",
        phase=phase.identifier,
        group=group.identifier,
        status=group_status.value,
    )
    return ExecutedTestCaseGroup(
        identifier=group.identifier,
        status=group_status.value,
        name=group.name,
        description=group.description,
        test_cases=executed_tests,
    )


async def _execute_group_tests_serial(
    *,
    scenario_name: str,
    phase: Phase,
    group: TestCaseGroup,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> list[ExecutedTestCase]:
    """Execute tests in group order, one at a time."""
    executed_tests: list[ExecutedTestCase] = []
    for test_id in group.tests:
        test_case_definition = replace(
            test_plan.test_cases[test_id],
            fail_on_new=test_plan.resolve_fail_on_new(group, test_id),
        )
        executed_tests.append(
            await _execute_test_case(
                scenario_name=scenario_name,
                phase=phase,
                group=group,
                definition=test_case_definition,
                planned=planned_executions[test_case_definition.test_id],
                mode=mode,
                testbed=testbed,
                broker=broker,
                parameters_dir=parameters_dir,
                output_dir=output_dir,
                data_model=data_model,
                learning_execution_cache=learning_execution_cache,
                output=output,
                hooks=hooks,
            )
        )
    return executed_tests


async def _execute_group_tests_parallel(
    *,
    scenario_name: str,
    phase: Phase,
    group: TestCaseGroup,
    mode: ExecutionMode,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> list[ExecutedTestCase]:
    """Execute tests in parallel with optional max concurrency."""
    semaphore = _build_parallel_semaphore(group.strategy.maximum)
    tasks: list[asyncio.Task[tuple[int, ExecutedTestCase]]] = []

    for index, test_id in enumerate(group.tests):
        test_case_definition = replace(
            test_plan.test_cases[test_id],
            fail_on_new=test_plan.resolve_fail_on_new(group, test_id),
        )
        tasks.append(
            asyncio.create_task(
                _execute_test_case_with_optional_semaphore(
                    index=index,
                    semaphore=semaphore,
                    scenario_name=scenario_name,
                    phase=phase,
                    group=group,
                    definition=test_case_definition,
                    planned=planned_executions[test_case_definition.test_id],
                    mode=mode,
                    testbed=testbed,
                    broker=broker,
                    parameters_dir=parameters_dir,
                    output_dir=output_dir,
                    data_model=data_model,
                    learning_execution_cache=learning_execution_cache,
                    output=output,
                    hooks=hooks,
                )
            )
        )

    indexed_tests = await asyncio.gather(*tasks)
    indexed_tests.sort(key=lambda item: item[0])
    return [test_case for _, test_case in indexed_tests]


async def _execute_test_case_with_optional_semaphore(
    *,
    index: int,
    semaphore: asyncio.Semaphore | None,
    scenario_name: str,
    phase: Phase,
    group: TestCaseGroup,
    definition: TestCaseDefinition,
    planned: PlannedExecution,
    mode: ExecutionMode,
    testbed: Testbed,
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> tuple[int, ExecutedTestCase]:
    """Execute one test case with optional group-level concurrency limiting."""
    if semaphore is None:
        return (
            index,
            await _execute_test_case(
                scenario_name=scenario_name,
                phase=phase,
                group=group,
                definition=definition,
                planned=planned,
                mode=mode,
                testbed=testbed,
                broker=broker,
                parameters_dir=parameters_dir,
                output_dir=output_dir,
                data_model=data_model,
                learning_execution_cache=learning_execution_cache,
                output=output,
                hooks=hooks,
            ),
        )

    async with semaphore:
        return (
            index,
            await _execute_test_case(
                scenario_name=scenario_name,
                phase=phase,
                group=group,
                definition=definition,
                planned=planned,
                mode=mode,
                testbed=testbed,
                broker=broker,
                parameters_dir=parameters_dir,
                output_dir=output_dir,
                data_model=data_model,
                learning_execution_cache=learning_execution_cache,
                output=output,
                hooks=hooks,
            ),
        )


def _build_parallel_semaphore(maximum: int | None) -> asyncio.Semaphore | None:
    """Build optional concurrency semaphore from strategy maximum."""
    if maximum is None:
        return None
    return asyncio.Semaphore(maximum)


def _build_blocked_phase(
    *,
    scenario_name: str,
    phase: Phase,
    test_plan: TestPlan,
    block: _PhaseBlock,
) -> ExecutedPhase:
    """Build blocked phase output when a scenario cannot progress."""
    return ExecutedPhase(
        identifier=phase.identifier,
        status=ResultStatus.BLOCKED.value,
        name=phase.name,
        description=phase.description,
        test_case_groups=[
            _build_blocked_group(
                scenario_name,
                phase.identifier,
                test_plan.test_case_groups[group_name],
                test_plan,
                block,
            )
            for group_name in phase.test_case_groups
        ],
    )


def _build_blocked_group(
    scenario_name: str,
    phase_name: str,
    group: TestCaseGroup,
    test_plan: TestPlan,
    block: _PhaseBlock,
) -> ExecutedTestCaseGroup:
    """Record every test case of a group as BLOCKED for ``block``."""
    return ExecutedTestCaseGroup(
        identifier=group.identifier,
        status=ResultStatus.BLOCKED.value,
        name=group.name,
        description=group.description,
        test_cases=[
            _blocked_test_case(
                scenario_name,
                phase_name,
                group.identifier,
                test_plan.test_cases[test_id],
                block,
            )
            for test_id in group.tests
        ],
    )


def _blocked_test_case(
    scenario_name: str,
    phase_name: str,
    group_name: str,
    definition: TestCaseDefinition,
    block: _PhaseBlock,
) -> ExecutedTestCase:
    """Build one BLOCKED test case with the block's reason and kind."""
    return ExecutedTestCase(
        scenario=scenario_name,
        phase=phase_name,
        group=group_name,
        test_id=definition.test_id,
        title=definition.title,
        status=ResultStatus.BLOCKED.value,
        error=block.reason,
        block_kind=block.kind.value,
    )


def _abort_block(hooks: RunHooks) -> _PhaseBlock | None:
    """Return the block a hook abort imposes on items not started, or None."""
    if hooks.aborted is None:
        return None
    return _PhaseBlock(reason=hooks.aborted.message, kind=BlockKind.HOOK_ABORT)


def _build_aborted_scenario(
    scenario: Scenario,
    test_plan: TestPlan,
    abort: RunAbort,
    output: Output | None,
) -> ExecutedScenario:
    """Record every test case of a scenario that never started as BLOCKED."""
    _emit_legacy_status(
        output, f"Skipping scenario: {scenario.identifier} (run aborted by hook)"
    )
    block = _PhaseBlock(reason=abort.message, kind=BlockKind.HOOK_ABORT)
    phases = [
        _build_blocked_phase(
            scenario_name=scenario.identifier,
            phase=phase,
            test_plan=test_plan,
            block=block,
        )
        for phase in scenario.phases.values()
    ]
    return ExecutedScenario(
        identifier=scenario.identifier,
        status=_derive_scenario_status(phases).value,
        name=scenario.name,
        description=scenario.description,
        phases=phases,
    )


def _build_aborted_test_case(
    scenario_name: str,
    phase: Phase,
    group: TestCaseGroup,
    definition: TestCaseDefinition,
    abort: RunAbort,
    output: Output | None,
) -> ExecutedTestCase:
    """Record a test case that did not start because the run was aborted."""
    _emit_test_result(
        output,
        definition,
        status=ResultStatus.BLOCKED.value,
        detail=abort.message,
    )
    return _blocked_test_case(
        scenario_name,
        phase.identifier,
        group.identifier,
        definition,
        _PhaseBlock(reason=abort.message, kind=BlockKind.HOOK_ABORT),
    )


def _hook_skip_reason(reasons: list[str]) -> str:
    """Join the reasons of every hook that skipped one item."""
    return "; ".join(reasons)


def _build_hook_skipped_phase(
    *,
    scenario_name: str,
    phase: Phase,
    test_plan: TestPlan,
    reasons: list[str],
    output: Output | None,
) -> ExecutedPhase:
    """Record every test case of a phase a hook skipped as SKIPPED."""
    reason = _hook_skip_reason(reasons)
    _emit_legacy_status(output, f"Skipping phase: {phase.identifier} ({reason})")
    log_info(
        output,
        "Phase skipped by hook",
        scenario=scenario_name,
        phase=phase.identifier,
        reason=reason,
    )
    executed = ExecutedPhase(
        identifier=phase.identifier,
        status=ResultStatus.SKIPPED.value,
        name=phase.name,
        description=phase.description,
        test_case_groups=[
            _hook_skipped_group(
                scenario_name=scenario_name,
                phase_name=phase.identifier,
                group=test_plan.test_case_groups[group_name],
                test_plan=test_plan,
                reason=reason,
            )
            for group_name in phase.test_case_groups
        ],
    )
    if output is not None and output.active_progress is not None:
        output.active_progress.advance(
            _count_phase_tests(phase, test_plan),
            outcome=ResultStatus.SKIPPED.value,
        )
    return executed


def _hook_skipped_group(
    *,
    scenario_name: str,
    phase_name: str,
    group: TestCaseGroup,
    test_plan: TestPlan,
    reason: str,
) -> ExecutedTestCaseGroup:
    """Record every test case of a group a hook skipped as SKIPPED."""
    return ExecutedTestCaseGroup(
        identifier=group.identifier,
        status=ResultStatus.SKIPPED.value,
        name=group.name,
        description=group.description,
        test_cases=[
            _skipped_test_case(
                scenario_name,
                phase_name,
                group.identifier,
                test_plan.test_cases[test_id],
                reason=reason,
                kind=SkipKind.HOOK,
            )
            for test_id in group.tests
        ],
    )


def _plan_executions(
    *,
    mode: ExecutionMode,
    test_plan: TestPlan,
    project_root: Path,
    output: Output | None,
) -> dict[str, PlannedExecution]:
    """Preload jobs and required broker declarations for all test cases.

    A plan can reference the same job from many test cases, so each distinct
    job is loaded once and its plan is shared by every test case that uses it.
    """
    planned: dict[str, PlannedExecution] = {}
    planned_by_job: dict[str, PlannedExecution] = {}
    for test_case in test_plan.test_cases.values():
        execution = planned_by_job.get(test_case.job)
        if execution is None:
            execution = _plan_job(
                mode=mode,
                job=test_case.job,
                project_root=project_root,
            )
            planned_by_job[test_case.job] = execution
        if execution.planning_error is not None:
            log_warning(
                output,
                "Planning failed for test case",
                test_id=test_case.test_id,
                error=execution.planning_error,
            )
        planned[test_case.test_id] = execution
    referenced_groups = {
        name
        for scenario in test_plan.scenarios.values()
        for phase in scenario.phases.values()
        for name in phase.test_case_groups
    }
    unsupported: set[str] = set()
    for name in referenced_groups:
        group = test_plan.test_case_groups[name]
        for test_id in group.tests:
            job = planned[test_id].test_case_class
            if (
                job is not None
                and not job.supports_fail_on_new
                and test_plan.resolve_fail_on_new(group, test_id)
            ):
                unsupported.add(test_id)
    if unsupported:
        message = "Jobs do not support fail_on_new for tests " + ", ".join(
            sorted(unsupported)
        )
        log_warning(output, message)
        if output is not None:
            output.warning(message)
    return planned


def _plan_job(
    *,
    mode: ExecutionMode,
    job: str,
    project_root: Path,
) -> PlannedExecution:
    """Load one job and build the execution plan shared by its test cases."""
    try:
        test_case_class = load_test_case_class(job=job, project_root=project_root)
        required_brokers = _required_brokers_for_test_case_class(test_case_class)
    except (JobLoadError, RuntimeBrokerError) as error:
        return PlannedExecution(
            test_case_class=None,
            required_brokers={BrokerType.SSH},
            planning_error=str(error),
            planning_error_traceback=traceback.format_exc(),
            skip_reason=None,
        )
    skip_reason: str | None = None
    skip_kind: SkipKind | None = None
    if mode == ExecutionMode.LEARNING and not issubclass(
        test_case_class,
        LearningTestCase,
    ):
        skip_reason = "Learning mode requires tests to inherit LearningTestCase"
        skip_kind = SkipKind.LEARNING_MODE_UNSUPPORTED
    return PlannedExecution(
        test_case_class=test_case_class,
        required_brokers=required_brokers,
        planning_error=None,
        planning_error_traceback=None,
        skip_reason=skip_reason,
        skip_kind=skip_kind,
    )


def _required_brokers_for_test_case_class(
    test_case_class: type[TestCase],
) -> set[str]:
    """Read and normalize required broker declarations from a test class."""
    raw_required = getattr(test_case_class, "required_brokers", {BrokerType.SSH})
    if not isinstance(raw_required, set) or not raw_required:
        raise RuntimeBrokerError(
            f"{test_case_class.__name__}.required_brokers must be a non-empty set"
        )
    normalized: set[str] = set()
    for broker in raw_required:
        if not isinstance(broker, str):
            raise RuntimeBrokerError(
                f"{test_case_class.__name__}.required_brokers values must be strings"
            )
        normalized.add(normalize_broker_key(broker))
    return normalized


def _collect_planned_brokers(planned: dict[str, PlannedExecution]) -> set[str]:
    """Aggregate required brokers for all successfully planned test cases."""
    required: set[str] = set()
    for execution in planned.values():
        if execution.planning_error is None and execution.skip_reason is None:
            required.update(execution.required_brokers)
    if not required:
        return {BrokerType.SSH}
    return required


async def _execute_test_case(
    *,
    scenario_name: str,
    phase: Phase,
    group: TestCaseGroup,
    definition: TestCaseDefinition,
    planned: PlannedExecution,
    mode: ExecutionMode,
    testbed: Testbed,
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
    hooks: RunHooks,
) -> ExecutedTestCase:
    """Execute one test case, dispatching ``test_case_start`` and ``test_case_end``.

    When a hook skips the test case on ``test_case_start``, the job does not
    run at all (no setup, test or cleanup) and the test case is recorded
    SKIPPED with the hooks' reasons. ``test_case_end`` fires either way,
    followed by ``on_failure`` or ``on_error`` for those outcomes.

    When the run is aborted the job does not run either, and the test case is
    recorded BLOCKED. An abort before ``test_case_start`` dispatches nothing;
    an abort on it still dispatches ``test_case_end``.
    """
    if hooks.aborted is not None:
        return _build_aborted_test_case(
            scenario_name, phase, group, definition, hooks.aborted, output
        )
    skip_reasons = await hooks.test_case_start(
        scenario_id=scenario_name,
        phase_id=phase.identifier,
        group_id=group.identifier,
        definition=definition,
        target_names=lambda: [
            device.name
            for device in _resolve_targets(
                testbed=testbed, phase=phase, group=group, test_case=definition
            )[0]
        ],
    )
    if hooks.aborted is not None:
        executed = _build_aborted_test_case(
            scenario_name, phase, group, definition, hooks.aborted, output
        )
    elif skip_reasons:
        reason = _hook_skip_reason(skip_reasons)
        _emit_test_result(
            output, definition, status=ResultStatus.SKIPPED.value, detail=reason
        )
        executed = _skipped_test_case(
            scenario_name,
            phase.identifier,
            group.identifier,
            definition,
            reason=reason,
            kind=SkipKind.HOOK,
        )
    else:
        started = perf_counter()
        executed = await _run_test_case(
            scenario_name=scenario_name,
            phase=phase,
            group=group,
            definition=definition,
            planned=planned,
            mode=mode,
            testbed=testbed,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            learning_execution_cache=learning_execution_cache,
            output=output,
        )
        executed.elapsed_seconds = perf_counter() - started
    await hooks.test_case_end(executed)
    return executed


async def _run_test_case(
    *,
    scenario_name: str,
    phase: Phase,
    group: TestCaseGroup,
    definition: TestCaseDefinition,
    planned: PlannedExecution,
    mode: ExecutionMode,
    testbed: Testbed,
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    learning_execution_cache: _LearningExecutionCache | None,
    output: Output | None,
) -> ExecutedTestCase:
    """Execute one test case, reusing an earlier execution in learning mode."""
    if mode != ExecutionMode.LEARNING or learning_execution_cache is None:
        return await _execute_test_case_once(
            scenario_name=scenario_name,
            phase=phase,
            group=group,
            definition=definition,
            planned=planned,
            mode=mode,
            testbed=testbed,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            output=output,
        )

    targets, target_error = _resolve_targets(
        testbed=testbed,
        phase=phase,
        group=group,
        test_case=definition,
    )
    if (
        target_error is not None
        or not targets
        or planned.planning_error is not None
        or planned.skip_reason is not None
    ):
        return await _execute_test_case_once(
            scenario_name=scenario_name,
            phase=phase,
            group=group,
            definition=definition,
            planned=planned,
            mode=mode,
            testbed=testbed,
            broker=broker,
            parameters_dir=parameters_dir,
            output_dir=output_dir,
            data_model=data_model,
            output=output,
            resolved_targets=(targets, target_error),
        )

    target_key = frozenset(device.name for device in targets)
    cached_entry = learning_execution_cache.get(definition.test_id)
    reused = False
    if cached_entry is None:
        task = asyncio.create_task(
            _execute_test_case_once(
                scenario_name=scenario_name,
                phase=phase,
                group=group,
                definition=definition,
                planned=planned,
                mode=mode,
                testbed=testbed,
                broker=broker,
                parameters_dir=parameters_dir,
                output_dir=output_dir,
                data_model=data_model,
                output=output,
                resolved_targets=(targets, target_error),
            )
        )
        cached_entry = _LearningCacheEntry(target_names=target_key, task=task)
        learning_execution_cache[definition.test_id] = cached_entry
    elif cached_entry.target_names != target_key:
        error = _format_conflicting_learning_targets_error(
            test_id=definition.test_id,
            learned_targets=cached_entry.target_names,
            current_targets=target_key,
        )
        log_warning(
            output,
            "Conflicting targets for test case in learning mode",
            scenario=scenario_name,
            phase=phase.identifier,
            group=group.identifier,
            test_id=definition.test_id,
            learned_targets=sorted(cached_entry.target_names),
            current_targets=sorted(target_key),
        )
        _emit_test_result(
            output,
            definition,
            status=ResultStatus.ERRORED.value,
            detail=error,
        )
        return _errored_test_case(
            scenario_name=scenario_name,
            phase_name=phase.identifier,
            group_name=group.identifier,
            definition=definition,
            error=error,
            error_code=ErrorCode.VALIDATION_ERROR,
        )
    else:
        _emit_legacy_status(
            output,
            (
                "Skipping test: "
                f"{definition.test_id} ({definition.title}) "
                "already learned earlier in this run"
            ),
        )
        log_info(
            output,
            "Reusing learned test execution",
            test_id=definition.test_id,
            scenario=scenario_name,
            phase=phase.identifier,
            group=group.identifier,
        )
        reused = True

    try:
        executed_test_case = await cached_entry.task
    except BaseException:
        if (
            not reused
            and learning_execution_cache.get(definition.test_id) is cached_entry
        ):
            learning_execution_cache.pop(definition.test_id, None)
        raise

    if (
        not reused
        and executed_test_case.status
        in {ResultStatus.SKIPPED.value, ResultStatus.ERRORED.value}
        and learning_execution_cache.get(definition.test_id) is cached_entry
    ):
        learning_execution_cache.pop(definition.test_id, None)

    if reused and output is not None and output.active_progress is not None:
        output.active_progress.advance_phase(1, outcome=executed_test_case.status)
    return _clone_executed_test_case_for_location(
        executed_test_case,
        scenario_name=scenario_name,
        phase_name=phase.identifier,
        group_name=group.identifier,
    )


def _format_conflicting_learning_targets_error(
    *,
    test_id: str,
    learned_targets: frozenset[str],
    current_targets: frozenset[str],
) -> str:
    """Build an actionable error message for conflicting learning target sets."""
    return (
        f"Test case '{test_id}' resolved to conflicting target device sets in "
        f"learning mode: already learned for {sorted(learned_targets)}, "
        f"cannot also learn for {sorted(current_targets)}. "
        "Learned parameters are stored per test ID, so distinct target sets "
        "must use distinct test IDs."
    )


async def _execute_test_case_once(
    *,
    scenario_name: str,
    phase: Phase,
    group: TestCaseGroup,
    definition: TestCaseDefinition,
    planned: PlannedExecution,
    mode: ExecutionMode,
    testbed: Testbed,
    broker: RuntimeBroker,
    parameters_dir: Path,
    output_dir: Path,
    data_model: Mapping[str, object] | None,
    output: Output | None,
    resolved_targets: tuple[list[Device], str | None] | None = None,
) -> ExecutedTestCase:
    _emit_legacy_status(
        output, f"Starting test: {definition.test_id} ({definition.title})"
    )
    if output is not None and output.active_progress is not None:
        output.active_progress.mark_running(definition.test_id)
    test_started = perf_counter()
    log_debug(
        output,
        "Test execution starting",
        scenario=scenario_name,
        phase=phase.identifier,
        group=group.identifier,
        test_id=definition.test_id,
        mode=mode.value,
    )
    if resolved_targets is None:
        targets, target_error = _resolve_targets(
            testbed=testbed,
            phase=phase,
            group=group,
            test_case=definition,
        )
    else:
        targets, target_error = resolved_targets
    if target_error is not None:
        log_warning(
            output,
            "Test target resolution failed",
            scenario=scenario_name,
            phase=phase.identifier,
            group=group.identifier,
            test_id=definition.test_id,
            error=target_error,
        )
        _emit_test_result(
            output,
            definition,
            status=ResultStatus.ERRORED.value,
            detail=target_error,
        )
        return _errored_test_case(
            scenario_name=scenario_name,
            phase_name=phase.identifier,
            group_name=group.identifier,
            definition=definition,
            error=target_error,
            error_code=ErrorCode.VALIDATION_ERROR,
        )
    if not targets:
        log_info(
            output,
            "Test skipped due to empty target set",
            scenario=scenario_name,
            phase=phase.identifier,
            group=group.identifier,
            test_id=definition.test_id,
        )
        _emit_test_result(
            output,
            definition,
            status=ResultStatus.SKIPPED.value,
            detail="No devices matched target selectors",
        )
        return _skipped_test_case(
            scenario_name=scenario_name,
            phase_name=phase.identifier,
            group_name=group.identifier,
            definition=definition,
            reason="No devices matched target selectors",
            kind=SkipKind.NO_MATCHING_TARGETS,
        )

    result_collector = ResultCollector()
    context = Context(
        test_id=definition.test_id,
        test_title=definition.title,
        mode=mode,
        testbed=testbed,
        targets=targets,
        broker=broker,
        output=output,
        parameters=ParameterManager(
            parameters_dir=parameters_dir,
            test_id=definition.test_id,
        ),
        results=result_collector,
        output_dir=output_dir,
        data_model=data_model,
        scenario=scenario_name,
        phase=phase.identifier,
        test_case_group=group.identifier,
        fail_on_new=bool(definition.fail_on_new),
    )

    if planned.planning_error is not None:
        log_warning(
            output,
            "Test skipped due to planning error",
            test_id=definition.test_id,
            error=planned.planning_error,
        )
        _emit_test_result(
            output,
            definition,
            status=ResultStatus.ERRORED.value,
            detail=planned.planning_error,
        )
        return _errored_test_case(
            scenario_name=scenario_name,
            phase_name=phase.identifier,
            group_name=group.identifier,
            definition=definition,
            error=planned.planning_error,
            error_code=ErrorCode.PLANNING_ERROR,
            error_traceback=planned.planning_error_traceback,
        )

    if planned.skip_reason is not None:
        _emit_test_result(
            output,
            definition,
            status=ResultStatus.SKIPPED.value,
            detail=planned.skip_reason,
        )
        return _skipped_test_case(
            scenario_name=scenario_name,
            phase_name=phase.identifier,
            group_name=group.identifier,
            definition=definition,
            reason=planned.skip_reason,
            kind=planned.skip_kind,
        )
    if planned.test_case_class is None:
        log_warning(
            output,
            "Planned test class missing",
            test_id=definition.test_id,
        )
        _emit_test_result(
            output,
            definition,
            status=ResultStatus.ERRORED.value,
            detail="Missing planned test case class",
        )
        return _errored_test_case(
            scenario_name=scenario_name,
            phase_name=phase.identifier,
            group_name=group.identifier,
            definition=definition,
            error="Missing planned test case class",
            error_code=ErrorCode.PLANNING_ERROR,
        )

    test_case = planned.test_case_class()
    test_error: str | None = None
    test_error_traceback: str | None = None

    try:
        await test_case.setup(context)
        await test_case.test(context)
    except Exception as error:  # noqa: BLE001
        log_warning(
            output,
            "Test execution raised exception",
            test_id=definition.test_id,
            error=error,
        )
        test_error = f"{error.__class__.__name__}: {error}"
        test_error_traceback = traceback.format_exc()
    finally:
        test_error, test_error_traceback = await _run_cleanup(
            test_case,
            context,
            test_error,
            test_error_traceback,
        )

    if test_error is not None:
        log_warning(
            output,
            "Test finished with error",
            test_id=definition.test_id,
            error=test_error,
        )
        _emit_test_result(
            output,
            definition,
            status=ResultStatus.ERRORED.value,
            detail=test_error,
        )
        return _errored_test_case(
            scenario_name=scenario_name,
            phase_name=phase.identifier,
            group_name=group.identifier,
            definition=definition,
            checks=result_collector.checks,
            command_executions=result_collector.command_executions,
            error=test_error,
            error_code=ErrorCode.EXECUTION_ERROR,
            error_traceback=test_error_traceback,
        )

    status = result_collector.derive_status().value
    log_debug(
        output,
        "Test execution finished",
        test_id=definition.test_id,
        status=status,
        checks=len(result_collector.checks),
        command_executions=len(result_collector.command_executions),
    )
    _emit_test_result(
        output,
        definition,
        status=status,
        elapsed_seconds=perf_counter() - test_started,
    )
    return ExecutedTestCase(
        scenario=scenario_name,
        phase=phase.identifier,
        group=group.identifier,
        test_id=definition.test_id,
        title=definition.title,
        status=status,
        metadata_sections=result_collector.metadata_sections,
        checks=result_collector.checks,
        command_executions=result_collector.command_executions,
        not_applicable_devices=result_collector.not_applicable_devices,
    )


def _errored_test_case(
    scenario_name: str,
    phase_name: str,
    group_name: str,
    definition: TestCaseDefinition,
    *,
    error: str,
    error_code: ErrorCode,
    checks: list[CheckResult] | None = None,
    command_executions: list[CommandExecution] | None = None,
    error_traceback: str | None = None,
) -> ExecutedTestCase:
    """Build a standardized errored test case output."""
    normalized_checks: list[CheckResult] = checks if checks is not None else []
    return ExecutedTestCase(
        scenario=scenario_name,
        phase=phase_name,
        group=group_name,
        test_id=definition.test_id,
        title=definition.title,
        status=ResultStatus.ERRORED.value,
        metadata_sections=[],
        checks=normalized_checks,
        command_executions=command_executions or [],
        error=error,
        error_code=error_code.value,
        error_traceback=error_traceback,
    )


def _clone_executed_test_case_for_location(
    test_case: ExecutedTestCase,
    *,
    scenario_name: str,
    phase_name: str,
    group_name: str,
) -> ExecutedTestCase:
    """Copy an executed test case while updating its execution location."""
    cloned = copy.deepcopy(test_case)
    cloned.scenario = scenario_name
    cloned.phase = phase_name
    cloned.group = group_name
    return cloned


def _skipped_test_case(
    scenario_name: str,
    phase_name: str,
    group_name: str,
    definition: TestCaseDefinition,
    *,
    reason: str,
    kind: SkipKind | None,
) -> ExecutedTestCase:
    """Build a standardized skipped test case output."""
    return ExecutedTestCase(
        scenario=scenario_name,
        phase=phase_name,
        group=group_name,
        test_id=definition.test_id,
        title=definition.title,
        status=ResultStatus.SKIPPED.value,
        metadata_sections=[],
        command_executions=[],
        error=reason,
        skip_kind=kind.value if kind is not None else None,
    )


async def _connect_targets_or_raise(
    broker: RuntimeBroker,
    targets: list[Device],
    required_brokers: set[str],
) -> None:
    """Connect all resolved target devices via runtime broker."""
    await broker.connect_targets(targets, required_brokers)


async def _prime_runtime_connections(
    *,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
    broker: RuntimeBroker,
    output: Output | None,
) -> None:
    """Connect all planned test targets once before phase execution.

    Every connection set is attempted, so the error lists every device that
    failed to connect, not just the first.
    """
    targets_by_brokers = _collect_prime_targets(
        testbed=testbed,
        test_plan=test_plan,
        planned_executions=planned_executions,
    )

    log_debug(
        output,
        "Runtime connection priming starting",
        broker_sets=len(targets_by_brokers),
    )
    failures: dict[tuple[str, str], ConnectFailure] = {}
    first_error: ConnectTargetsError | None = None
    first_traceback: str | None = None
    total_targets = sum(len(targets) for targets in targets_by_brokers.values())
    priming_started = perf_counter()
    if output is not None and not output.legacy_output and total_targets > 0:
        with output.progress("Connecting to devices", total=total_targets) as progress:
            first_error, first_traceback = await _prime_all_connection_sets(
                broker=broker,
                targets_by_brokers=targets_by_brokers,
                output=output,
                failures=failures,
                progress=progress,
            )
        if first_error is None and output.console.is_terminal:
            elapsed = format_duration(perf_counter() - priming_started)
            output.success(f"Connected to {total_targets} device(s) ({elapsed})")
    else:
        first_error, first_traceback = await _prime_all_connection_sets(
            broker=broker,
            targets_by_brokers=targets_by_brokers,
            output=output,
            failures=failures,
            progress=None,
        )
    if first_error is not None:
        raise RunExecutionError(
            format_connect_failures(tuple(failures.values())),
            code=ErrorCode.BROKER_ERROR,
            traceback_text=first_traceback,
        ) from first_error
    log_debug(output, "Runtime connection priming completed")


async def _prime_all_connection_sets(
    *,
    broker: RuntimeBroker,
    targets_by_brokers: dict[frozenset[str], dict[str, Device]],
    output: Output | None,
    failures: dict[tuple[str, str], ConnectFailure],
    progress: ProgressContext | None,
) -> tuple[ConnectTargetsError | None, str | None]:
    """Attempt every planned connection set, collecting connection failures."""
    first_error: ConnectTargetsError | None = None
    first_traceback: str | None = None
    for required_brokers, target_lookup in targets_by_brokers.items():
        try:
            await _prime_connection_set(
                broker=broker,
                required_brokers=required_brokers,
                target_lookup=target_lookup,
                output=output,
            )
            if progress is not None:
                progress.advance(len(target_lookup))
        except ConnectTargetsError as error:
            if first_error is None:
                first_error = error
                first_traceback = traceback.format_exc()
            for failure in error.failures:
                failures.setdefault((failure.device_name, failure.broker_key), failure)
        except RuntimeBrokerError as error:
            raise RunExecutionError(
                str(error),
                code=ErrorCode.BROKER_ERROR,
                traceback_text=traceback.format_exc(),
            ) from error
    return first_error, first_traceback


async def _prime_connection_set(
    *,
    broker: RuntimeBroker,
    required_brokers: frozenset[str],
    target_lookup: dict[str, Device],
    output: Output | None,
) -> None:
    """Connect one set of targets that share the same required brokers."""
    method_names = sorted(required_brokers)
    target_names = sorted(target_lookup)
    broker_name = broker.__class__.__name__
    set_started = perf_counter()
    _emit_legacy_status(
        output,
        (
            "Priming connection set: "
            f"broker={broker_name} "
            f"methods={','.join(method_names)} "
            f"targets={','.join(target_names)}"
        ),
    )
    log_info(
        output,
        "Priming connection set",
        broker=broker_name,
        methods=method_names,
        targets=target_names,
        target_count=len(target_names),
    )
    log_debug(
        output,
        "Priming broker connection set",
        required_brokers=method_names,
        targets=target_names,
    )
    await _connect_targets_or_raise(
        broker,
        list(target_lookup.values()),
        set(required_brokers),
    )
    elapsed = _format_elapsed(set_started)
    _emit_legacy_status(
        output,
        (
            "Primed connection set: "
            f"broker={broker_name} "
            f"methods={','.join(method_names)} "
            f"targets={','.join(target_names)} "
            f"duration={elapsed}"
        ),
    )
    log_info(
        output,
        "Primed connection set",
        broker=broker_name,
        methods=method_names,
        targets=target_names,
        target_count=len(target_names),
        duration=elapsed,
    )


def _collect_prime_targets(
    *,
    testbed: Testbed,
    test_plan: TestPlan,
    planned_executions: dict[str, PlannedExecution],
) -> dict[frozenset[str], dict[str, Device]]:
    """Collect per-broker target sets that require run-start connections."""
    targets_by_brokers: dict[frozenset[str], dict[str, Device]] = {}

    for scenario in test_plan.scenarios.values():
        for phase in scenario.phases.values():
            for group_name in phase.test_case_groups:
                group = test_plan.test_case_groups[group_name]
                for test_id in group.tests:
                    planned = planned_executions[test_id]
                    if _skip_planned_execution(planned):
                        continue

                    definition = test_plan.test_cases[test_id]
                    targets = _resolve_prime_targets(
                        testbed=testbed,
                        phase=phase,
                        group=group,
                        definition=definition,
                    )
                    if not targets:
                        continue

                    _add_targets_for_brokers(
                        targets_by_brokers=targets_by_brokers,
                        broker_key=frozenset(planned.required_brokers),
                        targets=targets,
                    )

    return targets_by_brokers


def _skip_planned_execution(planned: PlannedExecution) -> bool:
    """Return True when a planned execution should not be run."""
    return planned.planning_error is not None or planned.skip_reason is not None


def _resolve_prime_targets(
    *,
    testbed: Testbed,
    phase: Phase,
    group: TestCaseGroup,
    definition: TestCaseDefinition,
) -> list[Device]:
    """Resolve targets for run-start connection priming."""
    targets, target_error = _resolve_targets(
        testbed=testbed,
        phase=phase,
        group=group,
        test_case=definition,
    )
    if target_error is not None:
        return []
    return targets


def _add_targets_for_brokers(
    *,
    targets_by_brokers: dict[frozenset[str], dict[str, Device]],
    broker_key: frozenset[str],
    targets: list[Device],
) -> None:
    """Add resolved targets into per-broker-key lookup map."""
    grouped_targets = targets_by_brokers.setdefault(broker_key, {})
    for target in targets:
        grouped_targets[target.name] = target


async def _run_cleanup(
    test_case: TestCase,
    context: Context,
    test_error: str | None,
    test_error_traceback: str | None,
) -> tuple[str | None, str | None]:
    """Run test cleanup and preserve first execution error."""
    try:
        await test_case.cleanup(context)
    except Exception as cleanup_error:  # noqa: BLE001
        cleanup_traceback = traceback.format_exc()
        if test_error is None:
            return (
                f"{cleanup_error.__class__.__name__}: {cleanup_error}",
                cleanup_traceback,
            )
        if test_error_traceback is None:
            return test_error, cleanup_traceback
        return test_error, (
            f"{test_error_traceback}\n\nDuring cleanup:\n{cleanup_traceback}"
        )
    return test_error, test_error_traceback


def _create_broker(
    broker_factory: Callable[[], RuntimeBroker] | None,
    required_brokers: set[str],
    registry: PluginRegistry | None = None,
) -> RuntimeBroker:
    """Construct a broker instance for one test case execution."""
    if broker_factory is None:
        return RuntimeBroker(
            required_brokers=required_brokers,
            registry=registry,
        )
    return broker_factory()


def _is_legacy(output: Output | None) -> bool:
    """Return True when ``output`` is configured for legacy flat status lines."""
    return output is not None and output.legacy_output


def _emit_status(output: Output | None, message: str) -> None:
    """Print user-facing run status messages when output is available."""
    if output is None:
        return
    output.status(message)


def _emit_legacy_status(output: Output | None, message: str) -> None:
    """Emit a flat status line only when ``--legacy-output`` is active."""
    if not _is_legacy(output):
        return
    _emit_status(output, message)


def _emit_run_header(
    *,
    output: Output | None,
    mode: ExecutionMode,
    test_plan: TestPlan,
    plan_path: Path,
    testbed: Testbed,
) -> None:
    """Emit the concise opening banner for modern ``huginn run`` output."""
    if output is None or output.legacy_output:
        return
    header = format_run_header(
        mode=mode.value,
        plan_name=test_plan.name or plan_path.name,
        device_count=len(testbed.devices),
        test_count=_count_plan_tests(test_plan),
        is_terminal=output.console.is_terminal,
    )
    output.print_renderable(header)


def _count_plan_tests(test_plan: TestPlan) -> int:
    """Count total scheduled test case executions across all scenarios/phases."""
    return sum(
        _count_phase_tests(phase, test_plan)
        for scenario in test_plan.scenarios.values()
        for phase in scenario.phases.values()
    )


def _count_phase_tests(phase: Phase, test_plan: TestPlan) -> int:
    """Count total scheduled test case executions inside one phase."""
    return sum(
        len(test_plan.test_case_groups[group_name].tests)
        for group_name in phase.test_case_groups
    )


def _emit_execution_order(output: Output | None, test_plan: TestPlan) -> None:
    """Emit scenario/phase execution order to stdout in legacy mode."""
    if not _is_legacy(output):
        return
    if not test_plan.scenarios:
        _emit_status(output, "Execution order: (none)")
        return

    _emit_status(output, "Execution order:")
    for scenario in test_plan.scenarios.values():
        _emit_status(output, f"  Scenario: {scenario.identifier}")
        if not scenario.phases:
            _emit_status(output, "    Phases: (none)")
            continue
        for phase_name in scenario.phases:
            _emit_status(output, f"    Phase: {phase_name}")


def _emit_phase_rollup(
    output: Output | None,
    scenario_name: str,
    phase: ExecutedPhase,
    elapsed: float,
) -> None:
    """Emit per-phase status counts after completion."""
    if output is None:
        return
    if not output.legacy_output:
        output.print_renderable(
            format_phase_tally_line(
                scenario_name=scenario_name,
                phase=phase,
                elapsed=elapsed,
                is_terminal=output.console.is_terminal,
            )
        )
        return
    statuses = _collect_phase_statuses(phase)
    counts = Counter(statuses)
    _emit_status(
        output,
        "Phase complete: "
        f"{scenario_name}."
        f"{phase.identifier} "
        f"status={phase.status} "
        f"total={len(statuses)} "
        f"passed={counts[ResultStatus.PASSED.value]} "
        f"failed={counts[ResultStatus.FAILED.value]} "
        f"errored={counts[ResultStatus.ERRORED.value]} "
        f"not_applicable={counts[ResultStatus.NOT_APPLICABLE.value]} "
        f"lost_applicability={counts[ResultStatus.LOST_APPLICABILITY.value]} "
        f"skipped={counts[ResultStatus.SKIPPED.value]} "
        f"blocked={counts[ResultStatus.BLOCKED.value]}",
    )
    _emit_status(
        output,
        f"Finished phase execution in {elapsed:.3f}s",
    )


def _collect_phase_statuses(phase: ExecutedPhase) -> list[str]:
    """Collect statuses for all tests within one executed phase."""
    statuses: list[str] = []
    for group in phase.test_case_groups:
        for test_case in group.test_cases:
            statuses.append(test_case.status)
    return statuses


def _emit_test_result(
    output: Output | None,
    definition: TestCaseDefinition,
    *,
    status: str,
    detail: str | None = None,
    elapsed_seconds: float | None = None,
) -> None:
    """Emit one-line test completion status and update active progress."""
    if output is None:
        return
    if output.legacy_output:
        suffix = f" ({detail})" if detail else ""
        _emit_status(
            output,
            f"Finished test: {definition.test_id} status={status}{suffix}",
        )
        return
    if output.active_progress is not None:
        output.active_progress.mark_finished(definition.test_id)
        output.active_progress.advance_phase(1, outcome=status)
    if output.verbose or status != ResultStatus.PASSED.value:
        output.print_renderable(
            format_test_result_line(
                test_id=definition.test_id,
                title=definition.title,
                status=status,
                elapsed_seconds=elapsed_seconds,
                detail=detail,
                is_terminal=output.console.is_terminal,
            )
        )


def _format_elapsed(started_at: float) -> str:
    """Format elapsed seconds from a perf_counter start timestamp."""
    return f"{perf_counter() - started_at:.3f}s"


def resolve_targets(
    *,
    testbed: Testbed,
    phase: Phase,
    group: TestCaseGroup,
    test_case: TestCaseDefinition,
) -> list[Device]:
    """Resolve the target device list for a test case.

    Applies the Phase -> TestCaseGroup -> TestCaseDefinition target
    selector intersection to narrow the testbed's device set.  Raises
    ``TargetResolutionError`` when a selector references an unknown
    device or the intersection is otherwise invalid.
    """
    devices, error = _resolve_targets(
        testbed=testbed,
        phase=phase,
        group=group,
        test_case=test_case,
    )
    if error is not None:
        raise TargetResolutionError(error)
    return devices


class TargetResolutionError(ValueError):
    """Raised when target device resolution fails."""


def _resolve_targets(
    *,
    testbed: Testbed,
    phase: Phase,
    group: TestCaseGroup,
    test_case: TestCaseDefinition,
) -> tuple[list[Device], str | None]:
    """Resolve targets with phase -> group -> test-case selector intersection.

    A test inherited through nested groups is also narrowed by the ``target``
    of every group on its inclusion path. When several paths include the same
    test, the result is the union of the devices each path selects.
    """
    devices: dict[str, Device] = {}
    for path in group.paths_for(test_case.test_id):
        path_devices, error = _resolve_path_targets(
            testbed=testbed,
            scopes=[
                (f"Phase '{phase.identifier}'", phase.target),
                (f"Test case group '{group.identifier}'", group.target),
                *(
                    (f"Test case group '{name}'", target)
                    for name, target in path.targets
                ),
                (f"Test case '{test_case.test_id}'", test_case.target),
            ],
        )
        if error is not None:
            return [], error
        devices.update((device.name, device) for device in path_devices)
    return list(devices.values()), None


def _resolve_path_targets(
    *,
    testbed: Testbed,
    scopes: list[tuple[str, TargetDefinition | None]],
) -> tuple[list[Device], str | None]:
    """Intersect the testbed's devices with each target scope in turn."""
    devices = list(testbed.devices.values())
    for scope_name, target in scopes:
        devices, error = _apply_target_scope(
            devices=devices,
            testbed=testbed,
            target=target,
            scope_name=scope_name,
        )
        if error is not None:
            return [], error
    return devices, None


def _resolve_target_devices(
    *,
    testbed: Testbed,
    devices: list[Device],
    target: TargetDefinition,
    scope_name: str,
) -> tuple[list[Device], str | None]:
    """Resolve target device list, validating explicit device references."""
    target_devices = target.devices
    if target_devices is None:
        return devices, None

    allowed_names = {device.name for device in devices}
    selected_devices: list[Device] = []
    for device_name in target_devices:
        device = testbed.devices.get(device_name)
        if device is None:
            return [], f"Unknown target device '{device_name}' in {scope_name}"
        if device_name not in allowed_names:
            continue
        selected_devices.append(device)
    return selected_devices, None


def _apply_target_scope(
    *,
    devices: list[Device],
    testbed: Testbed,
    target: TargetDefinition | None,
    scope_name: str,
) -> tuple[list[Device], str | None]:
    """Apply one target scope to an incoming device set."""
    if target is None:
        return devices, None

    selected_devices, error = _resolve_target_devices(
        testbed=testbed,
        devices=devices,
        target=target,
        scope_name=scope_name,
    )
    if error is not None:
        return [], error

    filtered = _apply_target_filters(selected_devices, target)
    if target.exclude_devices:
        exclude_set = set(target.exclude_devices)
        filtered = [d for d in filtered if d.name not in exclude_set]
    return filtered, None


def _apply_target_filters(
    devices: list[Device],
    target: TargetDefinition,
) -> list[Device]:
    """Apply optional groups/os filters to selected devices."""
    group_filter = set(target.groups or [])
    os_filter = set(target.os or [])

    filtered: list[Device] = []
    for device in devices:
        if group_filter and not group_filter.intersection(device.groups):
            continue
        if os_filter and device.os not in os_filter:
            continue
        filtered.append(device)
    return filtered


def _has_hook_abort(test_cases: list[ExecutedTestCase]) -> bool:
    """Return True when any test case was blocked by a hook abort."""
    return any(
        test_case.block_kind == BlockKind.HOOK_ABORT.value for test_case in test_cases
    )


def _derive_group_status(test_cases: list[ExecutedTestCase]) -> ResultStatus:
    return _derive_status_from_values(
        [test_case.status for test_case in test_cases],
        has_hook_abort=_has_hook_abort(test_cases),
    )


def _derive_phase_status(groups: list[ExecutedTestCaseGroup]) -> ResultStatus:
    test_cases = [test_case for group in groups for test_case in group.test_cases]
    return _derive_status_from_values(
        [group.status for group in groups],
        has_hook_abort=_has_hook_abort(test_cases),
    )


def _derive_status_from_values(
    statuses: list[str],
    *,
    has_hook_abort: bool = False,
) -> ResultStatus:
    """Roll statuses up into one, in precedence order.

    LOST_APPLICABILITY is a failure, so it outranks every passing status. It
    ranks below FAILED because a FAILED check found a real deviation in the
    state that was compared, which is the more specific result to surface; a
    lost device is still visible in its own check and in the summary count.

    A hook abort fails the run, so when any contained test case was blocked by
    ``BlockKind.HOOK_ABORT`` (and no higher-precedence failure occurred), the
    rollup is BLOCKED even if earlier tests passed. Learning-mode blocks
    (``BlockKind.DEPENDENCY_NOT_LEARNED``) do not override PASSED.

    When no failure or hook abort occurred and no item PASSED, a non-empty set
    of non-passing outcomes never rolls up to PASSED: all NOT_APPLICABLE yields
    NOT_APPLICABLE, any BLOCKED yields BLOCKED, and SKIPPED/NOT_APPLICABLE
    mixes yield SKIPPED.
    """
    if _contains_status(statuses, ResultStatus.ERRORED):
        return ResultStatus.ERRORED
    if _contains_status(statuses, ResultStatus.FAILED):
        return ResultStatus.FAILED
    if _contains_status(statuses, ResultStatus.LOST_APPLICABILITY):
        return ResultStatus.LOST_APPLICABILITY
    if has_hook_abort:
        return ResultStatus.BLOCKED
    if not statuses:
        return ResultStatus.PASSED
    if _contains_status(statuses, ResultStatus.PASSED):
        return ResultStatus.PASSED
    if _all_statuses_match(statuses, ResultStatus.NOT_APPLICABLE):
        return ResultStatus.NOT_APPLICABLE
    if _contains_status(statuses, ResultStatus.BLOCKED):
        return ResultStatus.BLOCKED
    if _all_statuses_in(
        statuses,
        {ResultStatus.SKIPPED, ResultStatus.NOT_APPLICABLE},
    ):
        return ResultStatus.SKIPPED
    return ResultStatus.PASSED


def _contains_status(statuses: list[str], status: ResultStatus) -> bool:
    """Return True when the given status exists in values."""
    return any(value == status.value for value in statuses)


def _all_statuses_match(statuses: list[str], status: ResultStatus) -> bool:
    """Return True when all values match the given status."""
    return bool(statuses) and all(value == status.value for value in statuses)


def _all_statuses_in(statuses: list[str], allowed: set[ResultStatus]) -> bool:
    """Return True when statuses is non-empty and every value is in allowed."""
    allowed_values = {status.value for status in allowed}
    return bool(statuses) and all(value in allowed_values for value in statuses)


def _build_summary(
    scenarios: list[ExecutedScenario],
    *,
    aborted: RunAbort | None = None,
) -> RunSummary:
    test_cases = _collect_test_cases(scenarios)
    statuses = [test_case.status for test_case in test_cases]
    counts = Counter(statuses)
    overall_status = _derive_status_from_values(
        statuses,
        has_hook_abort=aborted is not None or _has_hook_abort(test_cases),
    ).value
    return RunSummary(
        status=overall_status,
        total=len(statuses),
        passed=counts[ResultStatus.PASSED.value],
        failed=counts[ResultStatus.FAILED.value],
        errored=counts[ResultStatus.ERRORED.value],
        not_applicable=counts[ResultStatus.NOT_APPLICABLE.value],
        lost_applicability=counts[ResultStatus.LOST_APPLICABILITY.value],
        skipped=counts[ResultStatus.SKIPPED.value],
        blocked=counts[ResultStatus.BLOCKED.value],
        learning_mode_blocked=sum(
            test_case.block_kind == BlockKind.DEPENDENCY_NOT_LEARNED.value
            for test_case in test_cases
        ),
    )


def _collect_test_cases(scenarios: list[ExecutedScenario]) -> list[ExecutedTestCase]:
    """Collect every executed test case from scenario output."""
    return [
        test_case
        for scenario in scenarios
        for phase in scenario.phases
        for group in phase.test_case_groups
        for test_case in group.test_cases
    ]


def _derive_scenario_status(phases: list[ExecutedPhase]) -> ResultStatus:
    """Derive one scenario status from its executed phases."""
    test_cases = [
        test_case
        for phase in phases
        for group in phase.test_case_groups
        for test_case in group.test_cases
    ]
    return _derive_status_from_values(
        [phase.status for phase in phases],
        has_hook_abort=_has_hook_abort(test_cases),
    )
