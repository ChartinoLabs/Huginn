"""CLI interface for Huginn test automation framework.

This module provides the command-line interface for executing test plans
against infrastructure testbeds.
"""

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer

from huginn._version import __version__
from huginn.catalog_import import (
    DEFAULT_ARCHETYPES,
    DEFAULT_GROUP as DEFAULT_IMPORT_GROUP,
    CatalogImportError,
    ImportOptions,
    ImportPlan,
    ImportVerificationError,
    Scope,
    apply_import_plan,
    apply_testbed,
    check_import_plan,
    compute_import_plan,
    load_catalog,
)
from huginn.enums import (
    ErrorCode,
    ExecutionMode,
    IdStyle,
    MatchLevel,
    ReportFormat,
    TargetMode,
)
from huginn.execute import (
    ExecuteCommandResult,
    ExecuteCommandSpec,
    execute_commands,
    load_command_specs,
)
from huginn.inject import InjectPlan
from huginn.loaders import ConfigurationError, load_test_plan, load_testbed
from huginn.models import RunResult, RunSummary, Testbed, TestPlan
from huginn.output import Output
from huginn.output_renderers import RunResultSummary, ValidationResultSummary
from huginn.plan_filtering import PlanFilterOptions
from huginn.plugin_registry import PluginRegistry
from huginn.project_config import ProjectConfig, load_project_config
from huginn.prune import (
    PruneEdit,
    PruneError,
    PruneInput,
    PrunePlan,
    compute_prune_plan,
    find_latest_learning_results,
    parse_applicability_from_run,
    prepare_prune_edit,
    write_prune_edit,
)
from huginn.reconcile import (
    ReconcileError,
    apply_reconcile_plan,
    compute_reconcile_plan,
    copy_parameter_files,
    find_latest_testing_results,
    parse_failures_from_run,
    validate_after_reconcile,
)
from huginn.relearn import RelearnError, RelearnInput, parse_failed_test_ids
from huginn.runner import RunExecutionError, run_test_plan
from huginn.scope_providers import ScopeProviderError, resolve_scope
from huginn.unknown_keys import UnknownKeyWarning, emit_unknown_key_warnings
from huginn.validation import validate_inputs

app = typer.Typer(
    name="huginn",
    help="Async-first test automation framework for network infrastructure.",
    no_args_is_help=True,
)

NoUnknownKeyWarningsOption = Annotated[
    bool,
    typer.Option(
        "--no-unknown-key-warnings",
        help="Do not warn about unknown keys in the test plan or testbed.",
        envvar="HUGINN_NO_UNKNOWN_KEY_WARNINGS",
    ),
]


DebugOption = Annotated[
    bool,
    typer.Option(
        "--debug",
        help="Enable DEBUG-level logging.",
        envvar="HUGINN_DEBUG",
    ),
]

LogLevelOption = Annotated[
    str,
    typer.Option(
        "--log-level",
        help="Logging level (DEBUG, INFO, WARNING, ERROR).",
        envvar="HUGINN_LOG_LEVEL",
    ),
]

ShowLogsOption = Annotated[
    bool,
    typer.Option(
        "--show-logs",
        help="Stream logs to console in addition to file.",
        envvar="HUGINN_SHOW_LOGS",
    ),
]

LogFileOption = Annotated[
    Path | None,
    typer.Option(
        "--log-file",
        help="Path to log file (default: ./huginn.log).",
        envvar="HUGINN_LOG_FILE",
    ),
]

NoColorOption = Annotated[
    bool,
    typer.Option(
        "--no-color",
        help="Disable colored console output.",
        envvar="HUGINN_NO_COLOR",
    ),
]

LegacyOutputOption = Annotated[
    bool,
    typer.Option(
        "--legacy-output",
        help="Use legacy flat timestamped console output.",
        envvar="HUGINN_LEGACY_OUTPUT",
    ),
]

VerboseOption = Annotated[
    bool,
    typer.Option(
        "--verbose",
        help="Print a status line for every test case, including passing tests.",
        envvar="HUGINN_VERBOSE",
    ),
]


@app.callback()
def _load_project_defaults(ctx: typer.Context) -> None:
    """Apply ``[tool.huginn]`` defaults from ./pyproject.toml to every command.

    Defaults go into Click's ``default_map``, which ranks below CLI flags and
    ``HUGINN_*`` environment variables and above built-in defaults.
    """
    if ctx.invoked_subcommand == "version":
        return
    try:
        project_config = load_project_config(Path.cwd())
    except ConfigurationError as error:
        typer.echo(f"ERROR: {error}", err=True)
        raise typer.Exit(code=1) from error
    ctx.obj = project_config
    defaults = {
        name: str(value) if isinstance(value, Path) else value
        for name, value in project_config.cli_defaults().items()
    }
    ctx.default_map = _apply_project_defaults(ctx.command, defaults)


def _apply_project_defaults(command: object, defaults: dict[str, str | bool]) -> dict:
    """Map each (sub)command to the project defaults matching its options.

    Each matching option's ``--help`` default is labelled as coming from
    ``pyproject.toml``, so the help output says where the value came from.
    """
    subcommands = getattr(command, "commands", None)
    if subcommands is not None:
        return {
            name: _apply_project_defaults(subcommand, defaults)
            for name, subcommand in subcommands.items()
        }
    command_defaults = {}
    for param in getattr(command, "params", []):
        if param.name in defaults:
            command_defaults[param.name] = defaults[param.name]
            param.show_default = (
                f"{_display_default(defaults[param.name])} from pyproject.toml"
            )
    return command_defaults


def _display_default(value: str | bool) -> str:
    """Show a pyproject path default relative to the project directory."""
    if isinstance(value, bool):
        return "on" if value else "off"
    path = Path(value)
    if not path.is_absolute():
        return value
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return value


def _project_plugin_registry(ctx: typer.Context) -> PluginRegistry:
    """Build the plugin registry from the loaded ``[tool.huginn.plugins]``."""
    project_config = ctx.find_object(ProjectConfig) or ProjectConfig()
    return PluginRegistry(config=project_config.plugins)


def _from_project_defaults(ctx: typer.Context, name: str) -> bool:
    """Return whether option ``name`` took its value from ``[tool.huginn]``."""
    source = ctx.get_parameter_source(name)
    return source is not None and source.name == "DEFAULT_MAP"


def _drop_project_testbed_conflict(
    ctx: typer.Context,
    testbed: Path | None,
    inventory_plugin: str | None,
) -> tuple[Path | None, str | None]:
    """Let an explicit testbed or inventory plugin override the other's default.

    ``[tool.huginn]`` may set only one of the two, so when both arrive here
    the pyproject one is dropped in favour of the CLI or environment value.
    """
    if testbed is None or inventory_plugin is None:
        return testbed, inventory_plugin
    if _from_project_defaults(ctx, "testbed"):
        return None, inventory_plugin
    if _from_project_defaults(ctx, "inventory_plugin"):
        return testbed, None
    return testbed, inventory_plugin


@app.command()
def run(
    ctx: typer.Context,
    mode: Annotated[
        ExecutionMode,
        typer.Option(
            "--mode",
            "-m",
            help="Execution mode: 'learning' captures current state as baseline, "
            "'testing' compares against learned parameters.",
            envvar="HUGINN_MODE",
        ),
    ],
    plan: Annotated[
        Path | None,
        typer.Option(
            "--plan",
            "-p",
            help="Path to test plan YAML file or directory of YAML files "
            "(default: ./test_plan).",
            exists=True,
            file_okay=True,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PLAN",
        ),
    ] = None,
    testbed: Annotated[
        Path | None,
        typer.Option(
            "--testbed",
            "-t",
            help="Path to testbed YAML file defining device inventory "
            "(default: ./testbed.yaml).",
            exists=True,
            file_okay=True,
            dir_okay=False,
            resolve_path=True,
            envvar="HUGINN_TESTBED",
        ),
    ] = None,
    tags: Annotated[
        list[str] | None,
        typer.Option(
            "--tags",
            help="Filter test cases by tags. Only matching test cases will run.",
            envvar="HUGINN_TAGS",
        ),
    ] = None,
    exclude_tags: Annotated[
        list[str] | None,
        typer.Option(
            "--exclude-tags",
            help="Exclude test cases with matching tags.",
            envvar="HUGINN_EXCLUDE_TAGS",
        ),
    ] = None,
    scenario: Annotated[
        list[str] | None,
        typer.Option(
            "--scenario",
            help="Run only specified scenarios.",
            envvar="HUGINN_SCENARIO",
        ),
    ] = None,
    phase: Annotated[
        list[str] | None,
        typer.Option(
            "--phase",
            help="Run only specified phases.",
            envvar="HUGINN_PHASE",
        ),
    ] = None,
    test_case_group: Annotated[
        list[str] | None,
        typer.Option(
            "--test-case-group",
            help="Run only specified test case groups.",
            envvar="HUGINN_TEST_CASE_GROUP",
        ),
    ] = None,
    test_id: Annotated[
        list[str] | None,
        typer.Option(
            "--test-id",
            help="Run only specified test case IDs.",
            envvar="HUGINN_TEST_ID",
        ),
    ] = None,
    test_id_pattern: Annotated[
        str | None,
        typer.Option(
            "--test-id-pattern",
            help="Regex pattern to filter test case IDs (e.g. '-post-shutdown$').",
            envvar="HUGINN_TEST_ID_PATTERN",
        ),
    ] = None,
    data_model: Annotated[
        Path | None,
        typer.Option(
            "--data-model",
            "-d",
            help="Path to data model directory containing YAML files representing "
            "intended infrastructure state. Overrides data_model.path in the "
            "test plan. A relative path resolves against the current working "
            "directory.",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_DATA_MODEL",
        ),
    ] = None,
    inventory_plugin: Annotated[
        str | None,
        typer.Option(
            "--inventory-plugin",
            "-i",
            help="Use an inventory plugin instead of a static testbed YAML file.",
            envvar="HUGINN_INVENTORY_PLUGIN",
        ),
    ] = None,
    debug: DebugOption = False,
    log_level: LogLevelOption = "INFO",
    show_logs: ShowLogsOption = False,
    log_file: LogFileOption = None,
    no_color: NoColorOption = False,
    legacy_output: LegacyOutputOption = False,
    verbose: VerboseOption = False,
    results_dir: Annotated[
        Path | None,
        typer.Option(
            "--results-dir",
            help="Path to results directory (default: ./results/).",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_RESULTS_DIR",
        ),
    ] = None,
    parameters_dir: Annotated[
        Path | None,
        typer.Option(
            "--parameters-dir",
            help="Path to parameters directory (default: ./parameters/).",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PARAMETERS_DIR",
        ),
    ] = None,
    output_dir: Annotated[
        Path | None,
        typer.Option(
            "--output-dir",
            help="Path to output directory for run artifacts "
            "(default: <run-dir>/artifacts/).",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_OUTPUT_DIR",
        ),
    ] = None,
    no_unknown_key_warnings: NoUnknownKeyWarningsOption = False,
) -> None:
    """Execute a test plan against infrastructure.

    Run test cases defined in a test plan against devices specified in a testbed.
    In learning mode, current device state is captured as baseline parameters.
    In testing mode, current state is compared against learned parameters.

    Examples:
        huginn run -m testing -t testbed.yaml -p test_plan.yaml
        huginn run -m learning -t testbed.yaml -p test_plan.yaml --tags ospf
        huginn run -m testing -p test_plan.yaml -i huginn-netbox
    """
    plan = _resolve_plan_option(plan)
    resolved_results_dir = results_dir or Path.cwd() / "results"
    resolved_parameters_dir = parameters_dir or Path.cwd() / "parameters"

    testbed, inventory_plugin = _drop_project_testbed_conflict(
        ctx, testbed, inventory_plugin
    )
    testbed_path = _resolve_testbed_option(
        testbed=testbed,
        inventory_plugin=inventory_plugin,
    )

    output = _build_output(
        debug=debug,
        log_level=log_level,
        show_logs=show_logs,
        log_file=log_file,
        no_color=no_color,
        legacy_output=legacy_output,
        verbose=verbose,
    )
    if legacy_output:
        output.status(f"Starting run in {mode.value} mode")
    output.log_debug_fields(
        "CLI run options",
        plan=plan,
        testbed=testbed_path,
        data_model=data_model,
        inventory_plugin=inventory_plugin,
        tags=tags,
        exclude_tags=exclude_tags,
        scenario=scenario,
        phase=phase,
        test_case_group=test_case_group,
        test_id=test_id,
        log_level="DEBUG" if debug else log_level,
        show_logs=show_logs,
        log_file=log_file,
        results_dir=resolved_results_dir,
        output_dir=output_dir,
    )

    try:
        filters = _build_plan_filters(
            tags=tags,
            exclude_tags=exclude_tags,
            scenarios=scenario,
            phases=phase,
            test_case_groups=test_case_group,
            test_ids=test_id,
            test_id_pattern=test_id_pattern,
        )
        plugin_registry = _project_plugin_registry(ctx)
        result = asyncio.run(
            run_test_plan(
                mode=mode,
                testbed_path=testbed_path,
                inventory_plugin=inventory_plugin,
                plan_path=plan,
                filters=filters,
                project_root=Path.cwd(),
                parameters_dir=resolved_parameters_dir,
                results_dir=resolved_results_dir,
                output_dir=output_dir,
                output=output,
                registry=plugin_registry,
                data_model_path=data_model,
                unknown_key_warnings=not no_unknown_key_warnings,
            )
        )
    except ConfigurationError as error:
        output.error(f"ERROR: {error}")
        raise typer.Exit(code=1) from error
    except RunExecutionError as error:
        output.error(f"ERROR [{error.code.value}]: {error}")
        if error.traceback_text:
            output.error(error.traceback_text)
        raise typer.Exit(code=_exit_code_for_run_error(error.code)) from error

    if legacy_output:
        _report_legacy_run_summary(result, output)
    else:
        _report_modern_run_summary(result, output)
    if result.summary.total == 0:
        output.warning("No test cases were selected for execution")
    _report_learning_mode_blocks(result.summary, output)
    _report_abort(result, output)
    if _run_has_failures(result):
        raise typer.Exit(code=1)


@app.command()
def validate(
    ctx: typer.Context,
    plan: Annotated[
        Path,
        typer.Option(
            "--plan",
            "-p",
            help="Path to test plan YAML file or directory of YAML files to validate.",
            exists=True,
            file_okay=True,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PLAN",
        ),
    ],
    testbed: Annotated[
        Path | None,
        typer.Option(
            "--testbed",
            "-t",
            help="Path to testbed YAML file defining device inventory.",
            exists=True,
            file_okay=True,
            dir_okay=False,
            resolve_path=True,
            envvar="HUGINN_TESTBED",
        ),
    ] = None,
    tags: Annotated[
        list[str] | None,
        typer.Option(
            "--tags",
            help="Filter validation set by tags.",
            envvar="HUGINN_TAGS",
        ),
    ] = None,
    exclude_tags: Annotated[
        list[str] | None,
        typer.Option(
            "--exclude-tags",
            help="Exclude validation set by tags.",
            envvar="HUGINN_EXCLUDE_TAGS",
        ),
    ] = None,
    scenario: Annotated[
        list[str] | None,
        typer.Option(
            "--scenario",
            help="Validate only specified scenarios.",
            envvar="HUGINN_SCENARIO",
        ),
    ] = None,
    phase: Annotated[
        list[str] | None,
        typer.Option(
            "--phase",
            help="Validate only specified phases.",
            envvar="HUGINN_PHASE",
        ),
    ] = None,
    test_case_group: Annotated[
        list[str] | None,
        typer.Option(
            "--test-case-group",
            help="Validate only specified test case groups.",
            envvar="HUGINN_TEST_CASE_GROUP",
        ),
    ] = None,
    test_id: Annotated[
        list[str] | None,
        typer.Option(
            "--test-id",
            help="Validate only specified test case IDs.",
            envvar="HUGINN_TEST_ID",
        ),
    ] = None,
    test_id_pattern: Annotated[
        str | None,
        typer.Option(
            "--test-id-pattern",
            help="Regex pattern to filter test case IDs (e.g. '-post-shutdown$').",
            envvar="HUGINN_TEST_ID_PATTERN",
        ),
    ] = None,
    data_model: Annotated[
        Path | None,
        typer.Option(
            "--data-model",
            "-d",
            help="Path to data model directory containing YAML files representing "
            "intended infrastructure state. Overrides data_model.path in the "
            "test plan. A relative path resolves against the current working "
            "directory.",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_DATA_MODEL",
        ),
    ] = None,
    inventory_plugin: Annotated[
        str | None,
        typer.Option(
            "--inventory-plugin",
            "-i",
            help="Use an inventory plugin instead of a static testbed YAML file.",
            envvar="HUGINN_INVENTORY_PLUGIN",
        ),
    ] = None,
    debug: DebugOption = False,
    log_level: LogLevelOption = "INFO",
    show_logs: ShowLogsOption = False,
    log_file: LogFileOption = None,
    no_color: NoColorOption = False,
    legacy_output: LegacyOutputOption = False,
    parameters_dir: Annotated[
        Path | None,
        typer.Option(
            "--parameters-dir",
            help="Path to learned parameters directory used to detect copied "
            "test cases (default: ./parameters/).",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PARAMETERS_DIR",
        ),
    ] = None,
    no_unknown_key_warnings: NoUnknownKeyWarningsOption = False,
) -> None:
    """Validate testbed/plan inputs without executing tests."""
    testbed, inventory_plugin = _drop_project_testbed_conflict(
        ctx, testbed, inventory_plugin
    )
    testbed_path = _resolve_testbed_option(
        testbed=testbed,
        inventory_plugin=inventory_plugin,
    )

    output = _build_output(
        debug=debug,
        log_level=log_level,
        show_logs=show_logs,
        log_file=log_file,
        no_color=no_color,
        legacy_output=legacy_output,
    )
    if legacy_output:
        output.status("Starting validation")
    output.log_debug_fields(
        "CLI validate options",
        plan=plan,
        testbed=testbed_path,
        data_model=data_model,
        inventory_plugin=inventory_plugin,
        tags=tags,
        exclude_tags=exclude_tags,
        scenario=scenario,
        phase=phase,
        test_case_group=test_case_group,
        test_id=test_id,
        parameters_dir=parameters_dir,
        log_level="DEBUG" if debug else log_level,
        show_logs=show_logs,
        log_file=log_file,
    )
    try:
        result = asyncio.run(
            validate_inputs(
                testbed_path=testbed_path,
                inventory_plugin=inventory_plugin,
                plan_path=plan,
                filters=_build_plan_filters(
                    tags=tags,
                    exclude_tags=exclude_tags,
                    scenarios=scenario,
                    phases=phase,
                    test_case_groups=test_case_group,
                    test_ids=test_id,
                    test_id_pattern=test_id_pattern,
                ),
                project_root=Path.cwd(),
                results_dir=Path.cwd() / "results",
                output=output,
                data_model_path=data_model,
                unknown_key_warnings=not no_unknown_key_warnings,
                parameters_dir=parameters_dir or Path.cwd() / "parameters",
            )
        )
    except ConfigurationError as error:
        output.error(f"ERROR: {error}")
        raise typer.Exit(code=1) from error
    if legacy_output:
        output.status(f"Validation status: {'passed' if result.valid else 'failed'}")
        output.status(
            "Summary: "
            f"test_cases={len(result.test_cases)} "
            f"warnings={len(result.warnings)} "
            f"errors={len(result.errors)}"
        )
        output.status("Validation artifacts written to results/")

        for warning in result.warnings:
            output.warning(f"WARNING [{warning.code}]: {warning.message}")

        if not result.valid:
            for error in result.errors:
                output.error(f"ERROR [{error.code}]: {error.message}")
            raise typer.Exit(code=3)
    else:
        output.result(ValidationResultSummary(result=result, results_path="results/"))
        if not result.valid:
            raise typer.Exit(code=3)


def _summary_has_failures(summary: RunSummary) -> bool:
    """Return True when a run has failed, errored, lost or blocked test cases.

    NOT_APPLICABLE and SKIPPED results do not make a run fail. Neither do test
    cases blocked only because a phase they depend on was not run in learning
    mode: that is the expected outcome of learning a change-validation plan.
    """
    failure_blocked = summary.blocked - summary.learning_mode_blocked
    return (
        summary.failed > 0
        or summary.errored > 0
        or summary.lost_applicability > 0
        or failure_blocked > 0
    )


def _run_has_failures(result: RunResult) -> bool:
    """Return True when the run failed, including when a hook aborted it.

    Test cases blocked by a hook abort count as failure blocks. A run aborted
    before any test case was selected still fails.
    """
    return result.aborted is not None or _summary_has_failures(result.summary)


def _report_legacy_run_summary(result: RunResult, output: Output) -> None:
    """Print the legacy flat status and summary lines after ``huginn run``."""
    output.status(f"Run status: {result.summary.status}")
    output.status(
        "Summary: "
        f"total={result.summary.total} "
        f"passed={result.summary.passed} "
        f"failed={result.summary.failed} "
        f"errored={result.summary.errored} "
        f"not_applicable={result.summary.not_applicable} "
        f"lost_applicability={result.summary.lost_applicability} "
        f"skipped={result.summary.skipped} "
        f"blocked={result.summary.blocked}"
    )
    output.status("Run artifacts written to results/")
    output.status("Run report written to reports/latest/")


def _report_modern_run_summary(result: RunResult, output: Output) -> None:
    """Render the structured summary table and footer after ``huginn run``."""
    results_path = _relative_display_path(result.run_dir) or "results/"
    report_path = (
        _relative_display_path(result.report_path)
        if result.report_path is not None
        else "reports/latest/"
    )
    output.result(
        RunResultSummary(
            result=result,
            results_path=results_path,
            report_path=report_path,
        )
    )


def _relative_display_path(path: Path | None) -> str | None:
    """Format a path relative to cwd when inside it, else return its string."""
    if path is None:
        return None
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def _report_abort(result: RunResult, output: Output) -> None:
    """Say which hook aborted the run, on which event and why."""
    if result.aborted is not None:
        output.error(
            f"ERROR [hook_abort]: {result.aborted.message} "
            f"(event '{result.aborted.event}')"
        )


def _report_learning_mode_blocks(summary: RunSummary, output: Output) -> None:
    """Say how many blocked test cases were blocked only by learning mode."""
    if summary.learning_mode_blocked:
        output.status(
            f"{summary.learning_mode_blocked} test case(s) blocked because a phase "
            "they depend on was not run in learning mode; this does not fail the run"
        )


def _exit_code_for_run_error(code: ErrorCode) -> int:
    """Map structured run errors to deterministic CLI exit codes."""
    if code in {
        ErrorCode.CONFIGURATION_ERROR,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.PLANNING_ERROR,
    }:
        return 2
    return 1


def _resolve_plan_option(plan: Path | None) -> Path:
    """Apply default plan path when the user omits --plan."""
    if plan is not None:
        return plan
    default = Path.cwd() / "test_plan"
    if default.exists():
        return default.resolve()
    raise typer.BadParameter("No --plan specified and default ./test_plan not found.")


def _resolve_testbed_option(
    *,
    testbed: Path | None,
    inventory_plugin: str | None,
) -> Path | None:
    """Validate first-slice options and return required testbed path."""
    if testbed is not None and inventory_plugin is not None:
        raise typer.BadParameter(
            "--testbed and --inventory-plugin are mutually exclusive."
        )

    if testbed is None and inventory_plugin is None:
        default = Path.cwd() / "testbed.yaml"
        if default.exists():
            testbed = default.resolve()
        else:
            raise typer.BadParameter(
                "Either --testbed or --inventory-plugin must be specified "
                "(no default ./testbed.yaml found)."
            )

    return testbed


def _build_plan_filters(
    *,
    tags: list[str] | None,
    exclude_tags: list[str] | None,
    scenarios: list[str] | None,
    phases: list[str] | None,
    test_case_groups: list[str] | None,
    test_ids: list[str] | None,
    test_id_pattern: str | None = None,
) -> PlanFilterOptions:
    """Normalize CLI filter values into a single plan-filter object."""
    normalized_scenarios = _split_csv_option_values(scenarios)
    normalized_phases = _split_csv_option_values(phases)
    if normalized_phases and not normalized_scenarios:
        raise typer.BadParameter("--phase requires --scenario to be specified.")
    _validate_test_id_pattern(test_id_pattern)

    return PlanFilterOptions(
        tags=_split_csv_option_values(tags),
        exclude_tags=_split_csv_option_values(exclude_tags),
        scenarios=normalized_scenarios,
        phases=normalized_phases,
        test_case_groups=_split_csv_option_values(test_case_groups),
        test_ids=_split_csv_option_values(test_ids),
        test_id_pattern=test_id_pattern,
    )


def _validate_test_id_pattern(pattern: str | None) -> None:
    """Reject a --test-id-pattern value that is not a valid regular expression."""
    if pattern is None:
        return
    try:
        re.compile(pattern)
    except re.error as error:
        raise typer.BadParameter(
            f"Invalid regular expression {pattern!r}: {error}",
            param_hint="'--test-id-pattern'",
        ) from error


def _split_csv_option_values(values: list[str] | None) -> list[str] | None:
    """Split comma-separated CLI option values while preserving order."""
    if not values:
        return None

    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        for raw_item in value.split(","):
            item = raw_item.strip()
            if not item or item in seen:
                continue
            seen.add(item)
            normalized.append(item)
    return normalized or None


def _build_output(
    *,
    debug: bool,
    log_level: str,
    show_logs: bool,
    log_file: Path | None,
    no_color: bool = False,
    legacy_output: bool = False,
    verbose: bool = False,
) -> Output:
    """Build output coordinator for console and logging streams."""
    resolved_log_level = "DEBUG" if debug else log_level
    return Output(
        show_logs=show_logs,
        log_level=resolved_log_level,
        log_file=log_file,
        no_color=no_color,
        legacy_output=legacy_output,
        verbose=verbose,
    )


def _unknown_key_collector(disabled: bool) -> list[UnknownKeyWarning] | None:
    """Return a list to collect unknown-key warnings, or None when disabled."""
    return None if disabled else []


def _load_plan_for_command(
    plan: Path,
    output: Output,
    *,
    no_unknown_key_warnings: bool,
) -> TestPlan:
    """Load a test plan and print its unknown-key warnings, even if it fails."""
    unknown_keys = _unknown_key_collector(no_unknown_key_warnings)
    try:
        return load_test_plan(plan, unknown_keys=unknown_keys)
    finally:
        emit_unknown_key_warnings(output, unknown_keys)


def _run_reconcile(
    plan: Path,
    phase: str,
    scenario: str | None,
    results_dir: Path,
    parameters_dir: Path,
    output: "Output",
    *,
    no_unknown_key_warnings: bool = False,
) -> None:
    run_json_path = find_latest_testing_results(results_dir)
    output.status(f"Using results from {run_json_path.parent.name}")

    reconcile_input = parse_failures_from_run(
        run_json_path, phase, scenario_filter=scenario
    )

    if not reconcile_input.failing_tests:
        output.success(f"No failures found in phase '{phase}' -- nothing to reconcile")
        return

    if len(reconcile_input.scenarios_with_phase) > 1 and scenario is None:
        raise ReconcileError(
            f"Multiple scenarios contain phase '{phase}': "
            f"{reconcile_input.scenarios_with_phase}. "
            "Use --scenario to specify which one to reconcile."
        )
    scenario_name = reconcile_input.scenarios_with_phase[0]

    output.status(
        f"Found {len(reconcile_input.failing_tests)} failing test case(s) "
        f"across {len(reconcile_input.affected_group_ids)} group(s)"
    )

    test_plan = _load_plan_for_command(
        plan, output, no_unknown_key_warnings=no_unknown_key_warnings
    )
    plan_result = compute_reconcile_plan(
        reconcile_input, test_plan, phase, scenario_name
    )

    if not plan_result.new_test_cases and not plan_result.new_groups:
        output.success("Reconciliation already applied -- no changes needed")
        if plan_result.skipped_existing:
            output.warning(
                f"Skipped {len(plan_result.skipped_existing)} existing "
                "ID(s) (already reconciled)"
            )
        return

    apply_reconcile_plan(
        plan_path=plan,
        reconcile_plan=plan_result,
        phase_name=phase,
        output=output,
    )

    copied = copy_parameter_files(
        parameters_dir=parameters_dir,
        copies=plan_result.parameter_copies,
        output=output,
    )

    validate_after_reconcile(plan)

    output.success(
        f"Reconciliation complete: "
        f"{len(plan_result.new_test_cases)} new test case(s), "
        f"{len(plan_result.new_groups)} new group(s), "
        f"{copied} parameter file(s) copied"
    )
    if plan_result.skipped_existing:
        output.warning(
            f"Skipped {len(plan_result.skipped_existing)} existing "
            "ID(s) (already reconciled)"
        )


@app.command()
def reconcile(
    plan: Annotated[
        Path,
        typer.Option(
            "--plan",
            "-p",
            help="Path to test plan YAML file or directory of YAML files.",
            exists=True,
            file_okay=True,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PLAN",
        ),
    ],
    phase: Annotated[
        str,
        typer.Option(
            "--phase",
            help="Phase whose failures to reconcile. Combined with the scenario "
            "name to form the suffix for new test case IDs and group names.",
            envvar="HUGINN_PHASE",
        ),
    ],
    scenario: Annotated[
        str | None,
        typer.Option(
            "--scenario",
            help="Reconcile only the specified scenario. "
            "If omitted, all scenarios with the target phase are processed.",
            envvar="HUGINN_SCENARIO",
        ),
    ] = None,
    results_dir: Annotated[
        Path | None,
        typer.Option(
            "--results-dir",
            help="Path to results directory (default: ./results/).",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_RESULTS_DIR",
        ),
    ] = None,
    parameters_dir: Annotated[
        Path | None,
        typer.Option(
            "--parameters-dir",
            help="Path to parameters directory (default: ./parameters/).",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PARAMETERS_DIR",
        ),
    ] = None,
    debug: DebugOption = False,
    log_level: LogLevelOption = "INFO",
    show_logs: ShowLogsOption = False,
    log_file: LogFileOption = None,
    no_color: NoColorOption = False,
    legacy_output: LegacyOutputOption = False,
    no_unknown_key_warnings: NoUnknownKeyWarningsOption = False,
) -> None:
    """Reconcile failing test cases into new test case groups.

    After running a post-change phase in testing mode, some tests may fail
    because the golden parameters reflect pre-change state. This command
    creates new test case definitions and groups for the failing tests so
    they can be re-learned with post-change parameters.

    Examples:
        huginn reconcile -p test_plan.yaml --phase post-change
        huginn reconcile -p plans/ --phase post-change --scenario migration
    """
    resolved_results_dir = results_dir or Path.cwd() / "results"
    resolved_parameters_dir = parameters_dir or Path.cwd() / "parameters"

    output = _build_output(
        debug=debug,
        log_level=log_level,
        show_logs=show_logs,
        log_file=log_file,
        no_color=no_color,
        legacy_output=legacy_output,
    )
    output.status(f"Reconciling failures for phase '{phase}'")
    output.log_debug_fields(
        "CLI reconcile options",
        plan=plan,
        phase=phase,
        scenario=scenario,
        results_dir=resolved_results_dir,
        parameters_dir=resolved_parameters_dir,
        log_level="DEBUG" if debug else log_level,
    )

    try:
        _run_reconcile(
            plan,
            phase,
            scenario,
            resolved_results_dir,
            resolved_parameters_dir,
            output,
            no_unknown_key_warnings=no_unknown_key_warnings,
        )
    except (ReconcileError, ConfigurationError) as error:
        output.error(f"ERROR: {error}")
        raise typer.Exit(code=1) from error


@app.command()
def relearn(
    ctx: typer.Context,
    plan: Annotated[
        Path | None,
        typer.Option(
            "--plan",
            "-p",
            help="Path to test plan YAML file or directory of YAML files "
            "(default: ./test_plan).",
            exists=True,
            file_okay=True,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PLAN",
        ),
    ] = None,
    testbed: Annotated[
        Path | None,
        typer.Option(
            "--testbed",
            "-t",
            help="Path to testbed YAML file defining device inventory "
            "(default: ./testbed.yaml).",
            exists=True,
            file_okay=True,
            dir_okay=False,
            resolve_path=True,
            envvar="HUGINN_TESTBED",
        ),
    ] = None,
    scenario: Annotated[
        str | None,
        typer.Option(
            "--scenario",
            help="Re-learn only failures from the specified scenario.",
            envvar="HUGINN_SCENARIO",
        ),
    ] = None,
    phase: Annotated[
        str | None,
        typer.Option(
            "--phase",
            help="Re-learn only failures from the specified phase.",
            envvar="HUGINN_PHASE",
        ),
    ] = None,
    data_model: Annotated[
        Path | None,
        typer.Option(
            "--data-model",
            "-d",
            help="Path to data model directory containing YAML files representing "
            "intended infrastructure state. Overrides data_model.path in the "
            "test plan. A relative path resolves against the current working "
            "directory.",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_DATA_MODEL",
        ),
    ] = None,
    inventory_plugin: Annotated[
        str | None,
        typer.Option(
            "--inventory-plugin",
            "-i",
            help="Use an inventory plugin instead of a static testbed YAML file.",
            envvar="HUGINN_INVENTORY_PLUGIN",
        ),
    ] = None,
    results_dir: Annotated[
        Path | None,
        typer.Option(
            "--results-dir",
            help="Path to results directory (default: ./results/).",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_RESULTS_DIR",
        ),
    ] = None,
    parameters_dir: Annotated[
        Path | None,
        typer.Option(
            "--parameters-dir",
            help="Path to parameters directory (default: ./parameters/).",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PARAMETERS_DIR",
        ),
    ] = None,
    output_dir: Annotated[
        Path | None,
        typer.Option(
            "--output-dir",
            help="Path to output directory for run artifacts "
            "(default: <run-dir>/artifacts/).",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_OUTPUT_DIR",
        ),
    ] = None,
    debug: DebugOption = False,
    log_level: LogLevelOption = "INFO",
    show_logs: ShowLogsOption = False,
    log_file: LogFileOption = None,
    no_color: NoColorOption = False,
    legacy_output: LegacyOutputOption = False,
    no_unknown_key_warnings: NoUnknownKeyWarningsOption = False,
) -> None:
    """Re-learn parameters for failed tests from the latest testing run.

    Analyzes the most recent testing run results, identifies failed,
    errored and lost-applicability test cases, then re-runs only those tests
    in learning mode to refresh their baseline parameters. Each test is
    re-run only in the exact scenario and phase where it failed.

    Examples:
        huginn relearn -p test_plan -t testbed.yaml
        huginn relearn -p test_plan -t testbed.yaml --scenario link-shutdown-r1r2
        huginn relearn -p test_plan -t testbed.yaml --phase pre-change
    """
    resolved_plan = _resolve_plan_option(plan)
    resolved_results_dir = results_dir or Path.cwd() / "results"
    resolved_parameters_dir = parameters_dir or Path.cwd() / "parameters"

    testbed, inventory_plugin = _drop_project_testbed_conflict(
        ctx, testbed, inventory_plugin
    )
    testbed_path = _resolve_testbed_option(
        testbed=testbed,
        inventory_plugin=inventory_plugin,
    )

    output = _build_output(
        debug=debug,
        log_level=log_level,
        show_logs=show_logs,
        log_file=log_file,
        no_color=no_color,
        legacy_output=legacy_output,
    )
    output.status("Analyzing latest testing run for failures")
    output.log_debug_fields(
        "CLI relearn options",
        plan=resolved_plan,
        testbed=testbed_path,
        data_model=data_model,
        scenario=scenario,
        phase=phase,
        results_dir=resolved_results_dir,
        parameters_dir=resolved_parameters_dir,
    )

    try:
        relearn_input = _resolve_relearn_targets(
            resolved_results_dir, phase, scenario, output
        )
        if relearn_input is None:
            return

        _execute_relearn(
            relearn_input=relearn_input,
            plan_path=resolved_plan,
            testbed_path=testbed_path,
            inventory_plugin=inventory_plugin,
            parameters_dir=resolved_parameters_dir,
            results_dir=resolved_results_dir,
            output_dir=output_dir,
            data_model_path=data_model,
            output=output,
            plugin_registry=_project_plugin_registry(ctx),
            unknown_key_warnings=not no_unknown_key_warnings,
        )

    except (RelearnError, ReconcileError, ConfigurationError) as error:
        output.error(f"ERROR: {error}")
        raise typer.Exit(code=1) from error
    except RunExecutionError as error:
        output.error(f"ERROR [{error.code.value}]: {error}")
        if error.traceback_text:
            output.error(error.traceback_text)
        raise typer.Exit(code=_exit_code_for_run_error(error.code)) from error


def _resolve_relearn_targets(
    results_dir: Path,
    phase_filter: str | None,
    scenario_filter: str | None,
    output: Output,
) -> RelearnInput | None:
    """Find the latest testing run and parse failed test IDs.

    Returns None if no failures are found (and logs a success message).
    """
    run_json_path = find_latest_testing_results(results_dir)
    output.status(f"Using results from {run_json_path.parent.name}")

    relearn_input = parse_failed_test_ids(
        run_json_path,
        phase_filter=phase_filter,
        scenario_filter=scenario_filter,
    )

    if not relearn_input.test_ids:
        scope_parts = []
        if scenario_filter:
            scope_parts.append(f"scenario '{scenario_filter}'")
        if phase_filter:
            scope_parts.append(f"phase '{phase_filter}'")
        scope = " in " + ", ".join(scope_parts) if scope_parts else ""
        output.success(f"No failures found{scope} -- nothing to re-learn")
        return None

    output.status(
        f"Re-learning {len(relearn_input.contexts)} failed test context(s) "
        f"({len(relearn_input.test_ids)} test(s) "
        f"in {len(relearn_input.scenario_ids)} scenario(s), "
        f"{len(relearn_input.phase_ids)} phase(s)): "
        + ", ".join(
            f"{scenario_id}/{phase_id}/{test_id}"
            for scenario_id, phase_id, test_id in relearn_input.contexts
        )
    )
    return relearn_input


def _execute_relearn(
    *,
    relearn_input: RelearnInput,
    plan_path: Path,
    testbed_path: Path | None,
    inventory_plugin: str | None,
    parameters_dir: Path,
    results_dir: Path,
    output_dir: Path | None,
    data_model_path: Path | None,
    output: Output,
    plugin_registry: PluginRegistry,
    unknown_key_warnings: bool = True,
) -> None:
    """Run the failed tests in learning mode and report results."""
    filters = PlanFilterOptions(test_contexts=relearn_input.contexts)

    result = asyncio.run(
        run_test_plan(
            mode=ExecutionMode.LEARNING,
            testbed_path=testbed_path,
            inventory_plugin=inventory_plugin,
            plan_path=plan_path,
            filters=filters,
            project_root=Path.cwd(),
            parameters_dir=parameters_dir,
            results_dir=results_dir,
            output_dir=output_dir,
            output=output,
            registry=plugin_registry,
            data_model_path=data_model_path,
            unknown_key_warnings=unknown_key_warnings,
        )
    )

    output.status(
        f"Re-learn complete: "
        f"total={result.summary.total} "
        f"passed={result.summary.passed} "
        f"failed={result.summary.failed} "
        f"errored={result.summary.errored} "
        f"not_applicable={result.summary.not_applicable}"
    )
    _report_learning_mode_blocks(result.summary, output)
    _report_abort(result, output)

    if _run_has_failures(result):
        output.error(
            "Some tests failed during re-learning -- "
            "parameters may not have been updated"
        )
        raise typer.Exit(code=1)

    output.success(
        f"Successfully re-learned parameters for {result.summary.passed} test(s)"
    )


def _display_prune_input(prune_input: PruneInput, output: Output) -> None:
    """Log a summary of the parsed applicability data."""
    output.status(
        f"Found {len(prune_input.partial_tests)} partially applicable "
        f"and {len(prune_input.full_tests)} fully non-applicable test(s)"
    )

    if prune_input.partial_tests:
        output.status("Partially applicable tests (exclude_devices):")
        for entry in prune_input.partial_tests:
            na_devs = ", ".join(sorted(entry.not_applicable_devices.keys()))
            output.status(f"  {entry.test_id}: exclude {na_devs}")

    if prune_input.full_tests:
        output.status("Fully non-applicable tests (remove from groups):")
        for entry in prune_input.full_tests:
            output.status(f"  {entry.test_id}")


def _execute_prune_plan(
    plan_result: PrunePlan,
    plan: Path,
    dry_run: bool,
    output: Output,
) -> None:
    """Display, optionally apply, and summarize the prune plan."""
    has_changes = (
        plan_result.exclude_devices_updates
        or plan_result.exclude_from_groups
        or plan_result.orphaned_test_cases
    )
    if not has_changes:
        output.success("Pruning already applied -- no changes needed")
        if plan_result.skipped_already_pruned:
            output.warning(
                f"Skipped {len(plan_result.skipped_already_pruned)} "
                "already-pruned test(s)"
            )
        return

    edit = prepare_prune_edit(plan_path=plan, prune_plan=plan_result, output=output)
    _display_prune_plan_details(plan_result, output)
    _display_prune_removals(edit, output)
    counts = _prune_plan_counts(plan_result, edit)

    if dry_run:
        _report_prune_dry_run(counts, output)
        return

    write_prune_edit(edit)
    _report_prune_applied(counts, plan_result, output)


def _display_prune_plan_details(plan_result: PrunePlan, output: Output) -> None:
    """Log detailed info about planned prune changes."""
    if plan_result.exclude_devices_updates:
        output.status("Applying exclude_devices to test cases:")
        for test_id, devices in sorted(plan_result.exclude_devices_updates.items()):
            output.status(f"  {test_id}: exclude_devices={devices}")

    if plan_result.exclude_from_groups:
        output.status("Removing tests from groups:")
        for group_id, test_ids in sorted(plan_result.exclude_from_groups.items()):
            for tid in test_ids:
                output.status(f"  {tid} from {group_id}")

    if plan_result.orphaned_test_cases:
        output.status(
            "Removing orphaned test case definitions "
            "(not referenced by any group, including never-grouped tests):"
        )
        for tid in plan_result.orphaned_test_cases:
            output.status(f"  {tid}")


def _display_prune_removals(edit: PruneEdit, output: Output) -> None:
    """Log the groups, phases and scenarios that pruning left empty."""
    if edit.removed_groups:
        output.status("Removing emptied test case groups:")
        for group_id in edit.removed_groups:
            output.status(f"  {group_id}")
    if edit.removed_phases:
        output.status("Removing emptied phases:")
        for removed in edit.removed_phases:
            output.status(f"  {removed.phase_id} (scenario {removed.scenario_id})")
    if edit.removed_scenarios:
        output.status("Removing emptied scenarios:")
        for scenario_id in edit.removed_scenarios:
            output.status(f"  {scenario_id}")


@dataclass(frozen=True)
class _PruneCounts:
    """Totals reported at the end of a prune run."""

    device_updates: int
    group_updates: int
    orphans: int
    groups: int
    phases: int
    scenarios: int


def _prune_plan_counts(plan_result: PrunePlan, edit: PruneEdit) -> _PruneCounts:
    """Count the changes a prune run makes."""
    return _PruneCounts(
        device_updates=len(plan_result.exclude_devices_updates),
        group_updates=sum(
            len(tids) for tids in plan_result.exclude_from_groups.values()
        ),
        orphans=len(plan_result.orphaned_test_cases),
        groups=len(edit.removed_groups),
        phases=len(edit.removed_phases),
        scenarios=len(edit.removed_scenarios),
    )


def _prune_summary_parts(counts: _PruneCounts, *, dry_run: bool) -> list[str]:
    """Return the summary clauses for a dry-run or applied prune."""
    verb = "would be removed" if dry_run else "removed"
    parts = [
        f"{counts.device_updates} test(s) "
        + ("would get exclude_devices" if dry_run else "with exclude_devices"),
        f"{counts.group_updates} test(s) {verb} from groups",
    ]
    optional = (
        (counts.orphans, "test case definition(s)"),
        (counts.groups, "group(s)"),
        (counts.phases, "phase(s)"),
        (counts.scenarios, "scenario(s)"),
    )
    parts.extend(f"{count} {noun} {verb}" for count, noun in optional if count)
    return parts


def _report_prune_dry_run(counts: _PruneCounts, output: Output) -> None:
    """Report a dry-run prune summary."""
    parts = _prune_summary_parts(counts, dry_run=True)
    output.success(f"Dry run complete: {', '.join(parts)}")


def _report_prune_applied(
    counts: _PruneCounts,
    plan_result: PrunePlan,
    output: Output,
) -> None:
    """Report a completed prune summary."""
    parts = _prune_summary_parts(counts, dry_run=False)
    output.success(f"Prune complete: {', '.join(parts)}")
    if plan_result.skipped_already_pruned:
        output.warning(
            f"Skipped {len(plan_result.skipped_already_pruned)} already-pruned test(s)"
        )


@app.command()
def prune(
    plan: Annotated[
        Path,
        typer.Option(
            "--plan",
            "-p",
            help="Path to test plan YAML file or directory of YAML files.",
            exists=True,
            file_okay=True,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PLAN",
        ),
    ],
    results_dir: Annotated[
        Path | None,
        typer.Option(
            "--results-dir",
            help="Path to results directory (default: ./results/).",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_RESULTS_DIR",
        ),
    ] = None,
    debug: DebugOption = False,
    log_level: LogLevelOption = "INFO",
    show_logs: ShowLogsOption = False,
    log_file: LogFileOption = None,
    no_color: NoColorOption = False,
    legacy_output: LegacyOutputOption = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Show what would be pruned without modifying the test plan.",
        ),
    ] = False,
    remove_orphans: Annotated[
        bool,
        typer.Option(
            "--remove-orphans",
            help=(
                "Remove every test case definition that no group"
                " references after pruning, including ones never grouped."
            ),
        ),
    ] = False,
    no_unknown_key_warnings: NoUnknownKeyWarningsOption = False,
) -> None:
    """Prune non-applicable tests and device targets from the test plan.

    After running in learning mode, some tests return NOT_APPLICABLE for
    certain devices. This command reads the latest learning results and:

    - For tests where SOME devices are non-applicable: adds exclude_devices
      to the test case's target definition.
    - For tests where ALL devices are non-applicable: removes the test
      from every group that lists it in tests. Groups that inherit it
      through groups lose it with the child group.
    - Groups left with no tests and no child groups are removed, with their
      references in parent groups and phases. Phases and scenarios left
      empty are removed in turn.

    The pruned plan is validated before any file is written; if it would be
    invalid, nothing is changed and the command exits with code 1.

    Examples:
        huginn prune -p test_plan/
        huginn prune -p test_plan/ --dry-run
        huginn prune -p test_plan.yaml --results-dir ./results/
    """
    resolved_results_dir = results_dir or Path.cwd() / "results"

    output = _build_output(
        debug=debug,
        log_level=log_level,
        show_logs=show_logs,
        log_file=log_file,
        no_color=no_color,
        legacy_output=legacy_output,
    )
    output.status("Pruning non-applicable tests from test plan")
    output.log_debug_fields(
        "CLI prune options",
        plan=plan,
        results_dir=resolved_results_dir,
        log_level="DEBUG" if debug else log_level,
    )

    try:
        run_json_path = find_latest_learning_results(resolved_results_dir)
        output.status(f"Using results from {run_json_path.parent.name}")

        prune_input = parse_applicability_from_run(run_json_path)

        total_na = len(prune_input.partial_tests) + len(prune_input.full_tests)
        if total_na == 0 and not remove_orphans:
            output.success("No non-applicable tests found -- nothing to prune")
            return

        _display_prune_input(prune_input, output)

        test_plan_obj = _load_plan_for_command(
            plan, output, no_unknown_key_warnings=no_unknown_key_warnings
        )
        plan_result = compute_prune_plan(
            prune_input,
            test_plan_obj,
            remove_orphans=remove_orphans,
        )

        _execute_prune_plan(plan_result, plan, dry_run, output)

    except (PruneError, ConfigurationError) as error:
        output.error(f"ERROR: {error}")
        raise typer.Exit(code=1) from error


def _render_execute_results(
    results: list[ExecuteCommandResult],
    output: Output,
    *,
    show_prompt: bool = True,
) -> None:
    """Render execute results in a human-readable, copy-friendly format."""
    from rich.rule import Rule
    from rich.text import Text

    console = output.console

    for result in results:
        meta_parts = []
        if result.device_os:
            meta_parts.append(f"os={result.device_os}")
        meta_parts.append(f"broker={result.broker}")
        if result.elapsed_ms is not None:
            meta_parts.append(f"{result.elapsed_ms:.0f}ms")

        header = Text()
        if result.error is not None:
            header.append(result.device, style="bold red")
        else:
            header.append(result.device, style="bold cyan")
        header.append("  ", style="default")
        header.append(" | ".join(meta_parts), style="dim")

        console.print(Rule(header))

        if show_prompt:
            prompt = Text()
            prompt.append(
                f"{result.device}# ",
                style="bold green",
            )
            prompt.append(result.command, style="bold")
            console.print(prompt)

        body = result.raw_output or ""
        if body:
            console.print(body, highlight=False, markup=False)
        elif result.error is None:
            console.print(Text("(no output)", style="dim italic"))

        if result.error is not None:
            console.print(Text(f"\n{result.error}", style="red"))

        console.print()


def _resolve_execute_specs(
    *,
    device: str | None,
    command: str | None,
    commands: Path | None,
    broker: str,
) -> list[ExecuteCommandSpec]:
    """Validate execute CLI options and build the spec list."""
    if commands is not None:
        _reject_single_with_batch(device, command)
        return load_command_specs(commands)

    if device is not None and command is not None:
        return [ExecuteCommandSpec(device=device, command=command, broker=broker)]

    if device is not None or command is not None:
        raise typer.BadParameter(
            "--device and --command must both be specified together."
        )

    raise typer.BadParameter(
        "Either --device/--command or --commands must be specified."
    )


def _reject_single_with_batch(
    device: str | None,
    command: str | None,
) -> None:
    """Raise if single-command options are mixed with batch mode."""
    if device is not None or command is not None:
        raise typer.BadParameter(
            "--device/--command and --commands are mutually exclusive."
        )


def _check_execute_errors(
    results: list[ExecuteCommandResult],
    output: Output,
) -> None:
    """Check for errors in execute results and exit if any found."""
    has_errors = any(r.error is not None for r in results)
    if has_errors:
        error_count = sum(1 for r in results if r.error is not None)
        output.warning(f"{error_count} of {len(results)} command(s) had errors")
        raise typer.Exit(code=1)
    output.success(f"All {len(results)} command(s) succeeded")


@app.command()
def execute(
    testbed: Annotated[
        Path,
        typer.Option(
            "--testbed",
            "-t",
            help="Path to testbed YAML file defining device inventory.",
            exists=True,
            file_okay=True,
            dir_okay=False,
            resolve_path=True,
            envvar="HUGINN_TESTBED",
        ),
    ],
    device: Annotated[
        str | None,
        typer.Option(
            "--device",
            help="Device name from the testbed to execute against.",
        ),
    ] = None,
    command: Annotated[
        str | None,
        typer.Option(
            "--command",
            "-c",
            help="Command string or API path to execute on the device.",
        ),
    ] = None,
    commands: Annotated[
        Path | None,
        typer.Option(
            "--commands",
            help="Path to a YAML file defining batch command executions.",
            exists=True,
            file_okay=True,
            dir_okay=False,
            resolve_path=True,
        ),
    ] = None,
    broker: Annotated[
        str,
        typer.Option(
            "--broker",
            "-b",
            help="Broker type: ssh, http, or netconf (default: ssh).",
        ),
    ] = "ssh",
    no_prompt: Annotated[
        bool,
        typer.Option(
            "--no-prompt",
            help="Hide the simulated device prompt line above command output.",
        ),
    ] = False,
    debug: DebugOption = False,
    log_level: LogLevelOption = "INFO",
    show_logs: ShowLogsOption = False,
    log_file: LogFileOption = None,
    no_color: NoColorOption = False,
    legacy_output: LegacyOutputOption = False,
    no_unknown_key_warnings: NoUnknownKeyWarningsOption = False,
) -> None:
    """Execute ad-hoc commands on testbed devices.

    Run one or more commands against devices defined in a testbed file.
    Results are displayed in a human-readable format. Programmatic
    consumers should use the SDK directly (``huginn.execute``).

    Single-command mode requires both --device and --command.
    Batch mode uses --commands with a YAML file of command specifications.

    Examples:
        huginn execute -t testbed.yaml --device spine-01 -c "show version"
        huginn execute -t testbed.yaml --device ctrl-01 -c "/api/v1/status" -b http
        huginn execute -t testbed.yaml --commands commands.yaml
    """
    output = _build_output(
        debug=debug,
        log_level=log_level,
        show_logs=show_logs,
        log_file=log_file,
        no_color=no_color,
        legacy_output=legacy_output,
    )

    try:
        specs = _resolve_execute_specs(
            device=device,
            command=command,
            commands=commands,
            broker=broker,
        )
        from huginn.loaders import load_testbed

        unknown_keys = _unknown_key_collector(no_unknown_key_warnings)
        try:
            loaded_testbed = load_testbed(testbed, unknown_keys=unknown_keys)
        finally:
            emit_unknown_key_warnings(output, unknown_keys)
        output.status(f"Executing {len(specs)} command(s)")
        results = asyncio.run(
            execute_commands(
                testbed=loaded_testbed,
                specs=specs,
                output=output,
            )
        )

        _render_execute_results(results, output, show_prompt=not no_prompt)
        _check_execute_errors(results, output)

    except ConfigurationError as error:
        output.error(f"ERROR: {error}")
        raise typer.Exit(code=1) from error


inject_app = typer.Typer(
    name="inject",
    help="Inject job files into the test plan as new test cases.",
    no_args_is_help=True,
)
app.add_typer(inject_app)


@inject_app.command("new")
def inject_new(
    path: Annotated[
        Path,
        typer.Argument(
            help="Directory of job files or a single .py file.",
            exists=True,
            resolve_path=True,
        ),
    ],
    phase: Annotated[
        list[str] | None,
        typer.Option(
            "--phase",
            help="Phase(s) to wire the new group into directly.",
        ),
    ] = None,
    parent_group: Annotated[
        str | None,
        typer.Option(
            "--parent-group",
            help="Existing composite group to nest the new group under.",
        ),
    ] = None,
    plan: Annotated[
        Path | None,
        typer.Option(
            "--plan",
            "-p",
            help="Path to test plan directory (default: ./test_plan).",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PLAN",
        ),
    ] = None,
    id_style: Annotated[
        IdStyle,
        typer.Option(
            "--id-style",
            help="ID generation style. Only 'prefix-counter' is implemented.",
        ),
    ] = IdStyle.PREFIX_COUNTER,
    target_groups: Annotated[
        list[str] | None,
        typer.Option(
            "--target-groups",
            help="Device groups for targeting (comma-separated).",
        ),
    ] = None,
    tags: Annotated[
        list[str] | None,
        typer.Option(
            "--tags",
            help="Additional tags to apply (comma-separated).",
        ),
    ] = None,
    group: Annotated[
        str | None,
        typer.Option(
            "--group",
            help="Explicit group identifier (default: derived from path).",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Preview changes without writing.",
        ),
    ] = False,
    no_color: NoColorOption = False,
    legacy_output: LegacyOutputOption = False,
    no_unknown_key_warnings: NoUnknownKeyWarningsOption = False,
) -> None:
    """Create a new test case group from job files.

    Discovers job files in PATH, creates test case entries with auto-allocated
    IDs, and creates a new group. Use --phase to wire directly into a scenario
    phase, or --parent-group to nest under an existing composite group.

    Examples:
        huginn inject new jobs/iosxe/cdp/ --phase pre-change
        huginn inject new jobs/iosxe/vrf/ --parent-group state-baseline
        huginn inject new jobs/iosxe/bgp/ --parent-group state-baseline --dry-run
    """
    from huginn.inject import (
        InjectError,
        apply_inject_plan,
        compute_inject_plan,
    )

    output = Output(no_color=no_color, legacy_output=legacy_output)
    if not phase and not parent_group:
        output.error("Provide --phase or --parent-group (or both)")
        raise typer.Exit(code=1)

    plan_path = plan or Path.cwd() / "test_plan"
    project_root = plan_path.parent

    resolved_target_groups = _split_csv_option_values(target_groups)
    resolved_tags = _split_csv_option_values(tags)
    resolved_phases = _split_csv_option_values(phase)

    try:
        test_plan = _load_plan_for_command(
            plan_path, output, no_unknown_key_warnings=no_unknown_key_warnings
        )
    except ConfigurationError as exc:
        output.error(f"Failed to load test plan: {exc}")
        raise typer.Exit(code=1) from exc

    try:
        inject_plan = compute_inject_plan(
            job_path=path,
            project_root=project_root,
            test_plan=test_plan,
            group_id=group,
            is_new_group=True,
            target_groups=resolved_target_groups,
            tags=resolved_tags,
            phases=resolved_phases,
            parent_group=parent_group,
            id_style=id_style,
        )
    except InjectError as exc:
        output.error(str(exc))
        raise typer.Exit(code=1) from exc

    _display_inject_plan(inject_plan, output)

    if dry_run:
        output.status("Dry run — no changes written")
        return

    try:
        apply_inject_plan(plan_path=plan_path, inject_plan=inject_plan)
    except InjectError as exc:
        output.error(f"Failed to apply: {exc}")
        raise typer.Exit(code=1) from exc

    output.success(
        f"Injected {len(inject_plan.new_test_cases)} test case(s) "
        f"into new group '{inject_plan.group_id}'"
    )


@inject_app.command("into")
def inject_into(
    group: Annotated[
        str,
        typer.Argument(
            help="Existing group identifier to inject into.",
        ),
    ],
    path: Annotated[
        Path,
        typer.Argument(
            help="Directory of job files or a single .py file.",
            exists=True,
            resolve_path=True,
        ),
    ],
    plan: Annotated[
        Path | None,
        typer.Option(
            "--plan",
            "-p",
            help="Path to test plan directory (default: ./test_plan).",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PLAN",
        ),
    ] = None,
    id_style: Annotated[
        IdStyle,
        typer.Option(
            "--id-style",
            help="ID generation style. Only 'prefix-counter' is implemented.",
        ),
    ] = IdStyle.PREFIX_COUNTER,
    target_groups: Annotated[
        list[str] | None,
        typer.Option(
            "--target-groups",
            help="Device groups for targeting (comma-separated).",
        ),
    ] = None,
    tags: Annotated[
        list[str] | None,
        typer.Option(
            "--tags",
            help="Additional tags to apply (comma-separated).",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Preview changes without writing.",
        ),
    ] = False,
    no_color: NoColorOption = False,
    legacy_output: LegacyOutputOption = False,
    no_unknown_key_warnings: NoUnknownKeyWarningsOption = False,
) -> None:
    """Add job files to an existing test case group.

    Discovers job files in PATH, creates test case entries with auto-allocated
    IDs, and appends them to the specified existing group.

    Examples:
        huginn inject into cdp-global-baseline jobs/iosxe/cdp_global/
        huginn inject into iosxe-vrf-detail jobs/iosxe/vrf_detail/new_job.py
    """
    from huginn.inject import (
        InjectError,
        apply_inject_plan,
        compute_inject_plan,
    )

    plan_path = plan or Path.cwd() / "test_plan"
    project_root = plan_path.parent
    output = Output(no_color=no_color, legacy_output=legacy_output)

    resolved_target_groups = _split_csv_option_values(target_groups)
    resolved_tags = _split_csv_option_values(tags)

    try:
        test_plan = _load_plan_for_command(
            plan_path, output, no_unknown_key_warnings=no_unknown_key_warnings
        )
    except ConfigurationError as exc:
        output.error(f"Failed to load test plan: {exc}")
        raise typer.Exit(code=1) from exc

    if group not in test_plan.test_case_groups:
        output.error(f"Group '{group}' not found in test plan")
        raise typer.Exit(code=1)

    try:
        inject_plan = compute_inject_plan(
            job_path=path,
            project_root=project_root,
            test_plan=test_plan,
            group_id=group,
            is_new_group=False,
            target_groups=resolved_target_groups,
            tags=resolved_tags,
            id_style=id_style,
        )
    except InjectError as exc:
        output.error(str(exc))
        raise typer.Exit(code=1) from exc

    _display_inject_plan(inject_plan, output)

    if dry_run:
        output.status("Dry run — no changes written")
        return

    try:
        apply_inject_plan(plan_path=plan_path, inject_plan=inject_plan)
    except InjectError as exc:
        output.error(f"Failed to apply: {exc}")
        raise typer.Exit(code=1) from exc

    output.success(
        f"Injected {len(inject_plan.new_test_cases)} test case(s) "
        f"into existing group '{inject_plan.group_id}'"
    )


def _display_inject_plan(inject_plan: "InjectPlan", output: Output) -> None:
    """Display the inject plan to the user."""
    if inject_plan.skipped_jobs:
        output.status(f"Skipped {len(inject_plan.skipped_jobs)} job(s) already in plan")

    if not inject_plan.new_test_cases:
        output.status("No new jobs to inject")
        return

    action = "Creating new" if inject_plan.is_new_group else "Appending to"
    output.status(f"{action} group: {inject_plan.group_id}")
    if inject_plan.group_name:
        output.status(f"  Display name: {inject_plan.group_name}")

    output.status(f"  New test cases: {len(inject_plan.new_test_cases)}")
    for test_id, tc_entry in inject_plan.new_test_cases.items():
        output.status(f"    {test_id}: {tc_entry.get('title', '?')}")

    if inject_plan.parent_group:
        output.status(f"  Nesting under parent group: {inject_plan.parent_group}")
    if inject_plan.phase_updates:
        output.status(f"  Wiring into phase(s): {', '.join(inject_plan.phase_updates)}")


@app.command("import")
def import_(
    ctx: typer.Context,
    catalog: Annotated[
        str,
        typer.Option(
            "--catalog",
            help="Catalog directory, or name of an installed catalog package.",
            envvar="HUGINN_CATALOG",
        ),
    ],
    scope: Annotated[
        Path | None,
        typer.Option(
            "--scope",
            help="Scope file listing the features found on each device.",
            exists=True,
            dir_okay=False,
            resolve_path=True,
            envvar="HUGINN_SCOPE",
        ),
    ] = None,
    scope_provider: Annotated[
        str | None,
        typer.Option(
            "--scope-provider",
            help="Scope provider plugin as <name>[:<config>], instead of --scope.",
            envvar="HUGINN_SCOPE_PROVIDER",
        ),
    ] = None,
    taxonomy: Annotated[
        Path | None,
        typer.Option(
            "--taxonomy",
            help="Taxonomy file (default: taxonomy.yaml beside the catalog index).",
            exists=True,
            dir_okay=False,
            resolve_path=True,
            envvar="HUGINN_CATALOG_TAXONOMY",
        ),
    ] = None,
    testbed: Annotated[
        Path | None,
        typer.Option(
            "--testbed",
            "-t",
            help="Testbed to check scoped device names against "
            "(default: ./testbed.yaml if present; required with --target devices).",
            exists=True,
            file_okay=True,
            dir_okay=False,
            resolve_path=True,
            envvar="HUGINN_TESTBED",
        ),
    ] = None,
    plan: Annotated[
        Path | None,
        typer.Option(
            "--plan",
            "-p",
            help="Path to test plan directory (default: ./test_plan).",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            envvar="HUGINN_PLAN",
        ),
    ] = None,
    features: Annotated[
        list[str] | None,
        typer.Option(
            "--features",
            help="Only consider these scoped features (comma-separated).",
        ),
    ] = None,
    match_level: Annotated[
        MatchLevel,
        typer.Option(
            "--match-level",
            help="Broadest catalog field a feature may match.",
        ),
    ] = MatchLevel.FEATURE,
    archetype: Annotated[
        list[str] | None,
        typer.Option(
            "--archetype",
            help="Job archetypes to import (comma-separated; "
            "default: static-validation,volatile-validation).",
        ),
    ] = None,
    target: Annotated[
        TargetMode,
        typer.Option(
            "--target",
            help="Target new test cases by operating system or by device.",
        ),
    ] = TargetMode.OS,
    group: Annotated[
        str,
        typer.Option(
            "--group",
            help="Composite group that holds the imported groups.",
        ),
    ] = DEFAULT_IMPORT_GROUP,
    phase: Annotated[
        list[str] | None,
        typer.Option(
            "--phase",
            help="Phase(s) to wire the import group into.",
        ),
    ] = None,
    parent_group: Annotated[
        str | None,
        typer.Option(
            "--parent-group",
            help="Existing composite group to nest the import group under.",
        ),
    ] = None,
    tags: Annotated[
        list[str] | None,
        typer.Option(
            "--tags",
            help="Additional tags to apply (comma-separated).",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Report coverage, gaps and planned changes without writing.",
        ),
    ] = False,
    report_format: Annotated[
        ReportFormat,
        typer.Option(
            "--format",
            help="Report format.",
        ),
    ] = ReportFormat.TEXT,
    debug: DebugOption = False,
    log_level: LogLevelOption = "INFO",
    show_logs: ShowLogsOption = False,
    log_file: LogFileOption = None,
    no_color: NoColorOption = False,
    legacy_output: LegacyOutputOption = False,
    no_unknown_key_warnings: NoUnknownKeyWarningsOption = False,
) -> None:
    """Import catalog jobs that match the features scoped on each device.

    Reads the catalog index and the scope file, selects the catalog jobs
    whose subfeature, feature or category matches a scoped feature on a
    device of the same operating system, and adds them to the test plan.
    Reports each match and each feature with no matching job (a gap).
    Use --dry-run to report without writing.

    The scope comes from --scope, or from a scope provider plugin given
    with --scope-provider.

    Examples:
        huginn import --catalog ./catalog --scope scope.yaml --phase pre-change
        huginn import --catalog my_catalog --scope scope.yaml --dry-run --format json
        huginn import --catalog ./catalog --scope-provider my-provider:lab --dry-run
    """
    output = _build_output(
        debug=debug,
        log_level=log_level,
        show_logs=show_logs,
        log_file=log_file,
        no_color=no_color,
        legacy_output=legacy_output,
    )
    plan_path = _resolve_plan_option(plan)
    output.log_debug_fields(
        "CLI import options",
        catalog=catalog,
        scope=scope,
        scope_provider=scope_provider,
        plan=plan_path,
        dry_run=dry_run,
    )
    options = ImportOptions(
        match_level=match_level,
        archetypes=_csv_tuple(archetype) or DEFAULT_ARCHETYPES,
        target_mode=target,
        features=_csv_tuple(features),
        group_id=group,
        tags=_csv_tuple(tags),
        phases=_csv_tuple(phase),
        parent_group=parent_group,
    )
    if (scope is None) == (scope_provider is None):
        raise typer.BadParameter("Pass exactly one of --scope or --scope-provider.")
    try:
        import_plan = _compute_import(
            _ImportInputs(
                catalog=catalog,
                taxonomy=taxonomy,
                scope=scope,
                scope_provider=scope_provider,
                testbed=testbed,
                plan_path=plan_path,
                no_unknown_key_warnings=no_unknown_key_warnings,
            ),
            options,
            output,
            registry=_project_plugin_registry(ctx),
        )
        if not dry_run:
            check_import_plan(plan_path, import_plan)
    except (CatalogImportError, ConfigurationError, ScopeProviderError) as exc:
        output.error(f"ERROR: {exc}")
        raise typer.Exit(code=1) from exc

    if report_format is ReportFormat.JSON:
        typer.echo(json.dumps(import_plan.to_dict(), indent=2))
    else:
        _display_import_plan(import_plan, output)
    if dry_run:
        if report_format is ReportFormat.TEXT:
            output.status("Dry run — no changes written")
        return
    _write_import_plan(
        plan_path, import_plan, output, quiet=report_format is ReportFormat.JSON
    )


def _csv_tuple(values: list[str] | None) -> tuple[str, ...]:
    """Split comma-separated option values into a tuple, empty when none."""
    return tuple(_split_csv_option_values(values) or ())


@dataclass(frozen=True)
class _ImportInputs:
    """Where `huginn import` reads its catalog, scope, testbed and plan from."""

    catalog: str
    taxonomy: Path | None
    scope: Path | None
    scope_provider: str | None
    testbed: Path | None
    plan_path: Path
    no_unknown_key_warnings: bool


def _compute_import(
    inputs: _ImportInputs,
    options: ImportOptions,
    output: Output,
    *,
    registry: PluginRegistry,
) -> ImportPlan:
    """Load every import input and compute the import plan.

    Raises:
        CatalogImportError: If the catalog, testbed check or scope is bad.
        ConfigurationError: If the test plan or testbed cannot be loaded.
        ScopeProviderError: If the scope provider cannot be found or fails.
    """
    loaded_catalog = load_catalog(inputs.catalog, taxonomy=inputs.taxonomy)
    test_plan = _load_plan_for_command(
        inputs.plan_path, output, no_unknown_key_warnings=inputs.no_unknown_key_warnings
    )
    testbed = _load_import_testbed(inputs.testbed, options.target_mode)
    scope = asyncio.run(
        resolve_scope(
            scope_path=inputs.scope,
            scope_provider=inputs.scope_provider,
            project_root=Path.cwd(),
            testbed=testbed,
            registry=registry,
            plan_path=inputs.plan_path,
            catalog=loaded_catalog,
        )
    )
    scope = _check_scope_devices(scope, testbed, options.target_mode, output)
    return compute_import_plan(loaded_catalog, scope, test_plan, options)


def _load_import_testbed(testbed: Path | None, target: TargetMode) -> Testbed | None:
    """Load the testbed for an import, defaulting to ``./testbed.yaml``.

    Raises:
        CatalogImportError: If ``--target devices`` has no testbed.
        ConfigurationError: If the testbed cannot be loaded.
    """
    if testbed is None:
        default = Path.cwd() / "testbed.yaml"
        testbed = default if default.is_file() else None
    if testbed is None:
        if target is TargetMode.DEVICES:
            raise CatalogImportError(
                "--target devices needs a testbed to check device names: "
                "pass --testbed (no default ./testbed.yaml found)"
            )
        return None
    return load_testbed(testbed)


def _check_scope_devices(
    scope: Scope, testbed: Testbed | None, target: TargetMode, output: Output
) -> Scope:
    """Apply the testbed to the scope, when there is one, and print warnings.

    See ``catalog_import.apply_testbed``.

    Raises:
        CatalogImportError: If device targeting names a device the testbed
            does not define.
    """
    if testbed is None:
        return scope
    scope, warnings = apply_testbed(scope, testbed, target)
    for warning in warnings:
        output.warning(f"WARNING: {warning}")
    return scope


def _write_import_plan(
    plan_path: Path, import_plan: ImportPlan, output: Output, *, quiet: bool
) -> None:
    """Write an import plan; ``apply_import_plan`` checks the result."""
    if not import_plan.has_changes:
        if not quiet:
            output.success("Nothing to import -- the test plan is up to date")
        return
    try:
        apply_import_plan(plan_path, import_plan)
    except ImportVerificationError as exc:
        output.error(f"Imported test plan failed validation: {exc}")
        raise typer.Exit(code=1) from exc
    except CatalogImportError as exc:
        output.error(f"Failed to apply: {exc}")
        raise typer.Exit(code=1) from exc
    if not quiet:
        output.success(
            f"Imported {len(import_plan.new_test_cases)} test case(s) and "
            f"widened {len(import_plan.target_updates)} target(s) under group "
            f"'{import_plan.group_id}'"
        )


def _display_excluded_jobs(import_plan: ImportPlan, output: Output) -> None:
    """Print the jobs that scope exclusions kept out of the import."""
    if not import_plan.excluded_jobs:
        return
    output.status(
        f"Excluded {len(import_plan.excluded_jobs)} job(s) by scope exclusions"
    )
    for excluded in import_plan.excluded_jobs:
        output.status(
            f"  {excluded.device} ({excluded.os}) {excluded.job} "
            f"[excluded: {excluded.excluded}]"
        )


def _display_import_coverage(import_plan: ImportPlan, output: Output) -> None:
    """Print the taxonomy used, the matched features and the gaps."""
    if import_plan.taxonomy_path:
        output.status(f"Taxonomy: {import_plan.taxonomy_path}")
    else:
        output.status("No taxonomy: names must match the catalog exactly")
    output.status(f"Matched {len(import_plan.matches)} scoped feature(s)")
    for match in import_plan.matches:
        output.status(
            f"  {match.device} ({match.os}) {match.feature} "
            f"[{match.level}]: {len(match.jobs)} job(s)"
        )
    if import_plan.gaps:
        output.warning(f"No catalog jobs for {len(import_plan.gaps)} feature(s)")
        for gap in import_plan.gaps:
            output.warning(f"  {gap.feature} ({gap.os}): {', '.join(gap.devices)}")


def _display_import_plan(import_plan: ImportPlan, output: Output) -> None:
    """Print coverage, gaps and planned changes for an import."""
    _display_import_coverage(import_plan, output)
    if import_plan.skipped_jobs:
        output.status(f"Skipped {len(import_plan.skipped_jobs)} job(s) already in plan")
    _display_excluded_jobs(import_plan, output)
    for update in import_plan.target_updates:
        output.status(
            f"Widen {update.test_id} target.{update.field}: +{', '.join(update.added)}"
        )
    if not import_plan.new_test_cases:
        output.status("No new test cases to import")
        return
    output.status(
        f"New test cases: {len(import_plan.new_test_cases)} "
        f"under group '{import_plan.group_id}'"
    )
    for test_case in import_plan.new_test_cases:
        output.status(f"  {test_case.test_id}: {test_case.entry['title']}")
    if import_plan.parent_group:
        output.status(f"  Nesting under parent group: {import_plan.parent_group}")
    if import_plan.phases:
        output.status(f"  Wiring into phase(s): {', '.join(import_plan.phases)}")


@app.command()
def version() -> None:
    """Display the Huginn version."""
    typer.echo(f"huginn v{__version__}")


def main() -> None:
    """Entry point for the Huginn CLI."""
    app()
