"""Validation checks for testbed and test plan inputs."""

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from huginn.enums import BrokerType, ErrorCode
from huginn.inventory_plugins import (
    InventoryPluginError,
    resolve_inventory_testbed,
)
from huginn.jobs import JobLoadError, load_test_case_class
from huginn.loaders import ConfigurationError, load_plan_data_model, load_test_plan
from huginn.logging_helpers import log_debug, log_info, log_warning
from huginn.models import (
    Phase,
    Scenario,
    Testbed,
    TestCaseDefinition,
    TestCaseGroup,
    TestPlan,
)
from huginn.output import Output
from huginn.plan_filtering import PlanFilterOptions, filter_test_plan
from huginn.redundant_test_cases import (
    REDUNDANT_TEST_CASE_WARNING_CODE,
    describe_redundant_test_cases,
    find_redundant_test_cases,
)
from huginn.result_store import write_validation_result
from huginn.runner import _resolve_targets
from huginn.runtime_broker import RuntimeBrokerError, normalize_broker_key
from huginn.testcase import TestCase
from huginn.unknown_keys import UNKNOWN_KEY_WARNING_CODE, UnknownKeyWarning

CONFLICTING_TEST_TARGETS_ERROR_CODE = "conflicting_test_targets"


@dataclass
class ValidationCase:
    """Validation details for one phase/group/test-case execution node."""

    scenario: str
    phase: str
    group: str
    test_id: str
    title: str
    required_brokers: list[str]
    targets: list[str]


@dataclass
class ValidationIssue:
    """Structured validation issue with category code and message."""

    code: str
    message: str


@dataclass
class ValidationResult:
    """Top-level validation result."""

    valid: bool
    scenario_order: list[str]
    phase_order: list[str]
    required_brokers: list[str]
    test_cases: list[ValidationCase]
    warnings: list[ValidationIssue]
    errors: list[ValidationIssue]


async def validate_inputs(
    *,
    testbed_path: Path | None,
    inventory_plugin: str | None,
    plan_path: Path,
    filters: PlanFilterOptions,
    project_root: Path,
    results_dir: Path,
    output: Output | None = None,
    data_model_path: Path | None = None,
    unknown_key_warnings: bool = True,
    parameters_dir: Path | None = None,
) -> ValidationResult:
    """Validate configuration and emit a validation result.

    Unless `unknown_key_warnings` is false, each key in the testbed or test
    plan that the loaders do not read is reported as an `unknown_key` warning.
    Test cases that are copies of each other, judged partly by their learned
    parameters in `parameters_dir` (default: `project_root / "parameters"`),
    are reported as `redundant_test_case` warnings. Warnings never make the
    result invalid.
    """
    log_info(
        output,
        "Validation starting",
        plan=plan_path,
        testbed=testbed_path,
        inventory_plugin=inventory_plugin,
    )
    unknown_keys: list[UnknownKeyWarning] | None = [] if unknown_key_warnings else None
    try:
        testbed = await resolve_inventory_testbed(
            testbed_path=testbed_path,
            inventory_plugin=inventory_plugin,
            project_root=project_root,
            unknown_keys=unknown_keys,
        )
        loaded_plan = load_test_plan(plan_path, unknown_keys=unknown_keys)
        load_plan_data_model(
            plan_path=plan_path, test_plan=loaded_plan, override=data_model_path
        )
        test_plan = filter_test_plan(loaded_plan, filters)
        log_debug(
            output,
            "Validation inputs loaded",
            devices=len(testbed.devices),
            scenarios=len(test_plan.scenarios),
            phases=sum(
                len(scenario.phases) for scenario in test_plan.scenarios.values()
            ),
            groups=len(test_plan.test_case_groups),
            test_cases=len(test_plan.test_cases),
        )
    except (ConfigurationError, InventoryPluginError) as error:
        log_warning(output, "Validation configuration load failed", error=error)
        result = _build_configuration_error_result(
            str(error), _unknown_key_issues(unknown_keys, output)
        )
        _write_result(result=result, results_dir=results_dir)
        return result

    warnings = _unknown_key_issues(unknown_keys, output)
    errors: list[ValidationIssue] = []
    scenario_order, phase_order, order_errors = _resolve_phase_order(test_plan)
    log_debug(
        output,
        "Phase order resolved",
        scenario_order=scenario_order,
        phase_order=phase_order,
        dependency_errors=len(order_errors),
    )
    errors.extend(order_errors)

    required_by_case = _collect_required_brokers(
        test_plan=test_plan,
        project_root=project_root,
        errors=errors,
        output=output,
    )

    test_cases, target_warnings, target_errors = _collect_target_validations(
        test_plan=test_plan,
        testbed=testbed,
        scenario_order=scenario_order,
        phase_order=phase_order,
        required_by_case=required_by_case,
        output=output,
    )
    errors.extend(target_errors)
    errors.extend(
        _conflicting_target_issues(
            test_cases=test_cases,
            output=output,
        )
    )
    warnings.extend(target_warnings)
    warnings.extend(
        _redundant_test_case_issues(
            test_plan=test_plan,
            test_cases=test_cases,
            parameters_dir=parameters_dir or project_root / "parameters",
            output=output,
        )
    )

    all_required = _collect_all_required_brokers(required_by_case)
    result = ValidationResult(
        valid=not errors,
        scenario_order=scenario_order,
        phase_order=phase_order,
        required_brokers=all_required,
        test_cases=test_cases,
        warnings=warnings,
        errors=errors,
    )
    _write_result(result=result, results_dir=results_dir)
    log_info(
        output,
        "Validation completed",
        valid=result.valid,
        warnings=len(result.warnings),
        errors=len(result.errors),
        test_cases=len(result.test_cases),
        required_brokers=result.required_brokers,
    )
    return result


def _unknown_key_issues(
    unknown_keys: list[UnknownKeyWarning] | None,
    output: Output | None,
) -> list[ValidationIssue]:
    """Convert unknown-key warnings into warning-severity validation issues."""
    issues: list[ValidationIssue] = []
    for warning in unknown_keys or []:
        log_warning(
            output,
            "Validation unknown key warning",
            source=warning.source,
            key_path=warning.key_path,
            suggestion=warning.suggestion,
        )
        issues.append(
            ValidationIssue(code=UNKNOWN_KEY_WARNING_CODE, message=str(warning))
        )
    return issues


def _build_configuration_error_result(
    error: str,
    warnings: list[ValidationIssue],
) -> ValidationResult:
    """Build a result for fatal configuration parse/load errors."""
    return ValidationResult(
        valid=False,
        scenario_order=[],
        phase_order=[],
        required_brokers=[],
        test_cases=[],
        warnings=warnings,
        errors=[
            ValidationIssue(
                code=ErrorCode.CONFIGURATION_ERROR.value,
                message=error,
            )
        ],
    )


def _collect_target_validations(
    *,
    test_plan: TestPlan,
    testbed: Testbed,
    scenario_order: list[str],
    phase_order: list[str],
    required_by_case: dict[str, set[str]],
    output: Output | None,
) -> tuple[list[ValidationCase], list[ValidationIssue], list[ValidationIssue]]:
    """Resolve targets per execution node and collect warnings/errors."""
    test_cases: list[ValidationCase] = []
    warnings: list[ValidationIssue] = []
    errors: list[ValidationIssue] = []

    for scenario_name in scenario_order:
        scenario = test_plan.scenarios[scenario_name]
        for phase_name, phase in scenario.phases.items():
            if _qualified_phase_name(scenario_name, phase_name) not in phase_order:
                continue
            for group_name in phase.test_case_groups:
                group = test_plan.test_case_groups[group_name]
                for test_id in group.tests:
                    case = test_plan.test_cases[test_id]
                    target_names, warning, error = _validate_case_targets(
                        testbed=testbed,
                        phase=phase,
                        group=group,
                        case=case,
                    )
                    if warning is not None:
                        log_warning(
                            output,
                            "Validation target warning",
                            scenario=scenario.identifier,
                            phase=phase.identifier,
                            group=group.identifier,
                            test_id=case.test_id,
                            warning=warning,
                        )
                        warnings.append(
                            ValidationIssue(code="validation_warning", message=warning)
                        )
                    if error is not None:
                        log_warning(
                            output,
                            "Validation target error",
                            scenario=scenario.identifier,
                            phase=phase.identifier,
                            group=group.identifier,
                            test_id=case.test_id,
                            error=error,
                        )
                        errors.append(
                            ValidationIssue(
                                code=ErrorCode.VALIDATION_ERROR.value,
                                message=error,
                            )
                        )

                    test_cases.append(
                        _build_validation_case(
                            scenario_name=scenario.identifier,
                            phase_name=phase.identifier,
                            group_name=group.identifier,
                            case=case,
                            target_names=target_names,
                            required_by_case=required_by_case,
                        )
                    )

    return test_cases, warnings, errors


def _conflicting_target_issues(
    *,
    test_cases: list[ValidationCase],
    output: Output | None,
) -> list[ValidationIssue]:
    """Report test IDs that resolve to different non-empty target sets."""
    placements_by_test_id: dict[str, dict[frozenset[str], list[str]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for case in test_cases:
        if not case.targets:
            continue
        target_set = frozenset(case.targets)
        location = f"{case.scenario}/{case.phase}/{case.group}"
        placements_by_test_id[case.test_id][target_set].append(location)

    issues: list[ValidationIssue] = []
    for test_id, by_target_set in placements_by_test_id.items():
        if len(by_target_set) < 2:
            continue
        details = "; ".join(
            f"{', '.join(locations)} -> {sorted(target_set)}"
            for target_set, locations in by_target_set.items()
        )
        message = (
            f"Test case '{test_id}' resolves to conflicting non-empty target "
            f"device sets: {details}. Learned parameters are stored per test ID, "
            "so distinct target sets must use distinct test IDs."
        )
        log_warning(
            output,
            "Validation conflicting test targets",
            test_id=test_id,
            target_sets=[sorted(target_set) for target_set in by_target_set],
        )
        issues.append(
            ValidationIssue(
                code=CONFLICTING_TEST_TARGETS_ERROR_CODE,
                message=message,
            )
        )
    return issues


def _redundant_test_case_issues(
    *,
    test_plan: TestPlan,
    test_cases: list[ValidationCase],
    parameters_dir: Path,
    output: Output | None,
) -> list[ValidationIssue]:
    """Warn about groups of test cases that always produce the same result."""
    targets_by_test_id: dict[str, list[tuple[bool, list[str]]]] = defaultdict(list)
    for case in test_cases:
        group = test_plan.test_case_groups[case.group]
        strict = test_plan.resolve_fail_on_new(group, case.test_id)
        targets_by_test_id[case.test_id].append((strict, case.targets))
    issues: list[ValidationIssue] = []
    for test_ids in find_redundant_test_cases(
        test_plan=test_plan,
        targets_by_test_id=targets_by_test_id,
        parameters_dir=parameters_dir,
    ):
        log_warning(output, "Validation redundant test cases", test_ids=test_ids)
        issues.append(
            ValidationIssue(
                code=REDUNDANT_TEST_CASE_WARNING_CODE,
                message=describe_redundant_test_cases(test_plan, test_ids),
            )
        )
    return issues


def _validate_case_targets(
    *,
    testbed: Testbed,
    phase: Phase,
    group: TestCaseGroup,
    case: TestCaseDefinition,
) -> tuple[list[str], str | None, str | None]:
    """Resolve one case target set and return normalized diagnostics."""
    targets, target_error = _resolve_targets(
        testbed=testbed,
        phase=phase,
        group=group,
        test_case=case,
    )
    if target_error is not None:
        return [], None, target_error

    target_names = [device.name for device in targets]
    if target_names:
        return target_names, None, None

    warning = (
        f"{phase.identifier}/{group.identifier}/{case.test_id} has no matched targets"
    )
    return [], warning, None


def _build_validation_case(
    *,
    scenario_name: str,
    phase_name: str,
    group_name: str,
    case: TestCaseDefinition,
    target_names: list[str],
    required_by_case: dict[str, set[str]],
) -> ValidationCase:
    """Build one validation-case entry for the final result."""
    return ValidationCase(
        scenario=scenario_name,
        phase=phase_name,
        group=group_name,
        test_id=case.test_id,
        title=case.title,
        required_brokers=sorted(required_by_case.get(case.test_id, set())),
        targets=target_names,
    )


def _collect_all_required_brokers(required_by_case: dict[str, set[str]]) -> list[str]:
    """Collect sorted unique required brokers across all test cases."""
    return sorted({broker for req in required_by_case.values() for broker in req})


def _resolve_phase_order(
    test_plan: TestPlan,
) -> tuple[list[str], list[str], list[ValidationIssue]]:
    """Resolve deterministic scenario and phase order for validation."""
    scenario_order: list[str] = []
    phase_order: list[str] = []
    errors: list[ValidationIssue] = []

    for scenario_name, scenario in test_plan.scenarios.items():
        scenario_order.append(scenario_name)
        resolved, scenario_errors = _resolve_scenario_phase_order(scenario)
        phase_order.extend(
            _qualified_phase_name(scenario_name, phase_name) for phase_name in resolved
        )
        errors.extend(scenario_errors)

    return scenario_order, phase_order, errors


def _resolve_scenario_phase_order(
    scenario: Scenario,
) -> tuple[list[str], list[ValidationIssue]]:
    """Topologically sort phases within one scenario by dependency order."""
    resolved: list[str] = []
    errors: list[ValidationIssue] = []
    pending = set(scenario.phases.keys())

    while pending:
        progressed = False
        for phase_name in scenario.phases:
            if phase_name not in pending:
                continue
            phase = scenario.phases[phase_name]
            if all(dep in resolved for dep in phase.depends_on):
                resolved.append(phase_name)
                pending.remove(phase_name)
                progressed = True
        if not progressed:
            errors.append(
                ValidationIssue(
                    code=ErrorCode.VALIDATION_ERROR.value,
                    message=(
                        "Unable to resolve phase dependencies in scenario "
                        f"'{scenario.identifier}' for: {sorted(pending)}"
                    ),
                )
            )
            break

    return resolved, errors


def _qualified_phase_name(scenario_name: str, phase_name: str) -> str:
    """Build a stable qualified phase identifier."""
    return f"{scenario_name}.{phase_name}"


def _collect_required_brokers(
    *,
    test_plan: TestPlan,
    project_root: Path,
    errors: list[ValidationIssue],
    output: Output | None,
) -> dict[str, set[str]]:
    """Load each job class and collect declared broker requirements.

    Each distinct job is loaded once, however many test cases reference it.
    """
    required: dict[str, set[str]] = {}
    brokers_by_job: dict[str, set[str] | JobLoadError | RuntimeBrokerError] = {}
    for test_case in test_plan.test_cases.values():
        if test_case.job not in brokers_by_job:
            brokers_by_job[test_case.job] = _load_job_required_brokers(
                job=test_case.job,
                project_root=project_root,
            )
        outcome = brokers_by_job[test_case.job]
        if isinstance(outcome, set):
            required[test_case.test_id] = outcome
            continue
        log_warning(
            output,
            "Validation planning failed",
            test_id=test_case.test_id,
            error=outcome,
        )
        errors.append(
            ValidationIssue(
                code=ErrorCode.PLANNING_ERROR.value,
                message=f"{test_case.test_id}: {outcome}",
            )
        )
        required[test_case.test_id] = {BrokerType.SSH.value}
    return required


def _load_job_required_brokers(
    *,
    job: str,
    project_root: Path,
) -> set[str] | JobLoadError | RuntimeBrokerError:
    """Load one job and return its brokers, or the error that stopped it."""
    try:
        test_case_class = load_test_case_class(job=job, project_root=project_root)
        return _normalize_required_brokers(test_case_class)
    except (JobLoadError, RuntimeBrokerError) as error:
        return error


def _normalize_required_brokers(test_case_class: type[TestCase]) -> set[str]:
    """Normalize a test class required_brokers declaration."""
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


def _write_result(
    *,
    result: ValidationResult,
    results_dir: Path,
) -> None:
    """Persist validation result through Huginn's canonical JSON writer."""
    write_validation_result(result=result, results_dir=results_dir)
