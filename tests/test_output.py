"""Unit tests for output and logging coordination."""

import re
from pathlib import Path

import pytest
from rich.table import Table

from huginn.enums import BlockKind, ResultStatus
from huginn.models import (
    CheckResult,
    ExecutedPhase,
    ExecutedScenario,
    ExecutedTestCase,
    ExecutedTestCaseGroup,
    RunAbort,
    RunResult,
    RunSummary,
)
from huginn.output import Output
from huginn.output_renderers import (
    OutcomeCounts,
    RunResultSummary,
    ValidationResultSummary,
    format_phase_tally_line,
    render_outcome_bar,
)
from huginn.validation import ValidationCase, ValidationIssue, ValidationResult


def test_output_writes_logs_to_file(tmp_path: Path) -> None:
    """Output logger writes diagnostic entries to configured log file."""
    log_path = tmp_path / "huginn.log"
    output = Output(log_file=log_path, log_level="INFO", show_logs=False)

    output.log_info("hello %s", "world")

    contents = log_path.read_text(encoding="utf-8")
    assert "INFO" in contents
    assert "hello world" in contents


def test_output_status_methods_emit_without_error(tmp_path: Path) -> None:
    """Console output helpers run without raising exceptions."""
    output = Output(log_file=tmp_path / "huginn.log")

    output.status("status")
    output.success("success")
    output.warning("warning")
    output.error("error")


def test_output_error_preserves_bracketed_error_codes(tmp_path: Path) -> None:
    """Bracketed error codes are printed as plain text."""
    output = Output(log_file=tmp_path / "huginn.log")

    with output.error_console.capture() as capture:
        output.error("ERROR [configuration_error]: bad input")

    assert "[configuration_error]" in capture.get()


def test_output_logs_structured_fields_in_stable_format(tmp_path: Path) -> None:
    """Structured field helpers append deterministic key/value tokens."""
    log_path = tmp_path / "huginn.log"
    output = Output(log_file=log_path, log_level="DEBUG", show_logs=False)

    output.log_info_fields(
        "Run starting",
        mode="testing",
        plan=Path("test_plan.yaml"),
        empty="",
        enabled=True,
        retries=2,
        notes="hello world",
        optional=None,
    )

    contents = log_path.read_text(encoding="utf-8")
    assert "Run starting" in contents
    assert 'empty=""' in contents
    assert "enabled=true" in contents
    assert "mode=testing" in contents
    assert 'notes="hello world"' in contents
    assert "optional=none" in contents
    assert "plan=test_plan.yaml" in contents
    assert "retries=2" in contents


def test_output_timestamps_shown_only_when_piped_or_legacy(tmp_path: Path) -> None:
    """Piped and legacy output include millisecond timestamps; TTY omits them."""
    piped = Output(log_file=tmp_path / "piped.log", force_terminal=False)
    with piped.console.capture() as capture:
        piped.status("hello piped")
    assert re.search(r"\d{2}:\d{2}:\d{2}\.\d{3}", capture.get())

    tty = Output(log_file=tmp_path / "tty.log", force_terminal=True)
    with tty.console.capture() as capture:
        tty.status("hello tty")
    rendered_tty = capture.get()
    assert "hello tty" in rendered_tty
    assert not re.search(r"\d{2}:\d{2}:\d{2}\.\d{3}", rendered_tty)

    tty_no_color = Output(
        log_file=tmp_path / "tty_nc.log",
        force_terminal=True,
        no_color=True,
    )
    with tty_no_color.console.capture() as capture:
        tty_no_color.status("hello plain tty")
    assert not re.search(r"\d{2}:\d{2}:\d{2}\.\d{3}", capture.get())

    legacy_tty = Output(
        log_file=tmp_path / "legacy.log",
        force_terminal=True,
        legacy_output=True,
    )
    with legacy_tty.console.capture() as capture:
        legacy_tty.status("hello legacy")
    assert re.search(r"\d{2}:\d{2}:\d{2}\.\d{3}", capture.get())


def test_output_no_color_flag_and_env_var_disable_ansi(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`no_color=True` and `NO_COLOR=1` both suppress ANSI color sequences."""
    explicit = Output(
        log_file=tmp_path / "nc.log",
        no_color=True,
        force_terminal=True,
    )
    assert explicit.console.no_color is True
    assert explicit.error_console.no_color is True
    with explicit.console.capture() as capture:
        explicit.success("plain green")
    assert "\x1b[" not in capture.get()

    monkeypatch.setenv("NO_COLOR", "1")
    env_output = Output(log_file=tmp_path / "env_nc.log", force_terminal=True)
    assert env_output.console.no_color is True
    assert env_output.error_console.no_color is True


def test_output_creates_log_file_only_when_a_record_is_written(
    tmp_path: Path,
) -> None:
    """The log file is not created until the first record is logged."""
    log_path = tmp_path / "logs" / "huginn.log"
    output = Output(log_file=log_path, log_level="INFO")

    output.status("console output only")
    output.log_debug("filtered out by the log level")
    assert not log_path.exists()

    output.log_info("first record")
    assert "first record" in log_path.read_text(encoding="utf-8")


def test_output_progress_non_tty_degrades_to_plain_text(tmp_path: Path) -> None:
    """Progress context emits plain timestamped milestone lines when piped."""
    output = Output(log_file=tmp_path / "huginn.log", force_terminal=False)

    with output.console.capture() as capture:
        with output.progress("Connecting to devices", total=3) as progress:
            assert not progress.is_live
            progress.advance()
            progress.advance(2)
            assert progress.completed == 3

    rendered = capture.get()
    assert "Connecting to devices (0/3)..." in rendered
    assert "Connecting to devices (3/3) done" in rendered


def test_output_progress_tty_tracks_two_bars_and_parallel_tests(tmp_path: Path) -> None:
    """TTY progress supports stacked run/phase bars and concurrent active items."""
    output = Output(log_file=tmp_path / "huginn.log", force_terminal=True)

    with output.progress("Running tests", total=4) as progress:
        assert progress.is_live
        assert not progress.is_split_layout
        progress.start_phase("s1 / pre-change", total=2)
        progress.mark_running("test-1")
        progress.mark_running("test-2")
        with output.console.capture() as cap:
            output.console.print(progress.build_renderable())
        mid = cap.get()
        assert "Running tests" in mid
        assert "s1 / pre-change" in mid
        assert "Running: test-1, test-2" in mid

        progress.mark_finished("test-1")
        progress.advance_phase(1, outcome=ResultStatus.PASSED.value)
        progress.mark_finished("test-2")
        progress.advance_phase(1, outcome=ResultStatus.FAILED.value)
        assert progress.completed == 2
        progress.finish_phase()


def test_output_progress_with_show_logs_uses_split_layout_in_tty(
    tmp_path: Path,
) -> None:
    """Combining progress + --show-logs in a TTY activates the Live/Layout split."""
    output = Output(
        log_file=tmp_path / "huginn.log",
        show_logs=True,
        log_level="INFO",
        force_terminal=True,
    )
    original_handler = output._console_log_handler
    assert original_handler is not None
    assert original_handler in output.logger.handlers

    with output.progress("Running tests", total=2) as progress:
        assert progress.is_live
        assert progress.is_split_layout
        # Direct stderr handler is paused while the split handler is attached.
        assert original_handler not in output.logger.handlers
        output.log_info("SSH session established to core-rtr-01")
        with output.console.capture() as cap:
            output.console.print(progress.build_renderable())
        panel_text = cap.get()
        assert "Progress" in panel_text
        assert "Logs (--show-logs)" in panel_text
        assert "SSH session established to core-rtr-01" in panel_text

    # Standard console log handler is restored after the live view exits.
    assert original_handler in output.logger.handlers


def test_output_progress_with_show_logs_falls_back_when_piped(tmp_path: Path) -> None:
    """Non-TTY runs do not activate Live/Layout even when --show-logs is set."""
    output = Output(
        log_file=tmp_path / "huginn.log",
        show_logs=True,
        force_terminal=False,
    )

    with output.progress("Running tests", total=1) as progress:
        assert not progress.is_live
        assert not progress.is_split_layout


def test_output_result_renders_run_dynamic_columns_and_collapsed_blocks(
    tmp_path: Path,
) -> None:
    """`Output.result()` renders dynamic columns and collapses blocked phases."""
    passed_case = ExecutedTestCase(
        scenario="s1",
        phase="pre",
        group="g1",
        test_id="t-pass",
        title="Pass check",
        status=ResultStatus.PASSED.value,
        elapsed_seconds=0.1,
    )
    failed_case = ExecutedTestCase(
        scenario="s1",
        phase="val",
        group="g2",
        test_id="t-fail",
        title="Fail check",
        status=ResultStatus.FAILED.value,
        checks=[CheckResult(status=ResultStatus.FAILED.value, message="OSPF down")],
        elapsed_seconds=0.2,
    )
    blocked_cases = [
        ExecutedTestCase(
            scenario="s1",
            phase="post",
            group="g3",
            test_id=f"t-block-{idx}",
            title=f"Post check {idx}",
            status=ResultStatus.BLOCKED.value,
            error="Blocked because phase 'val' failed",
        )
        for idx in range(3)
    ]
    run_result = RunResult(
        summary=RunSummary(
            status=ResultStatus.FAILED.value,
            total=5,
            passed=1,
            failed=1,
            errored=0,
            not_applicable=0,
            skipped=0,
            blocked=3,
        ),
        scenarios=[
            ExecutedScenario(
                identifier="s1",
                status=ResultStatus.FAILED.value,
                phases=[
                    ExecutedPhase(
                        identifier="pre",
                        status=ResultStatus.PASSED.value,
                        test_case_groups=[
                            ExecutedTestCaseGroup(
                                identifier="g1",
                                status=ResultStatus.PASSED.value,
                                test_cases=[passed_case],
                            )
                        ],
                        elapsed_seconds=0.1,
                    ),
                    ExecutedPhase(
                        identifier="val",
                        status=ResultStatus.FAILED.value,
                        test_case_groups=[
                            ExecutedTestCaseGroup(
                                identifier="g2",
                                status=ResultStatus.FAILED.value,
                                test_cases=[failed_case],
                            )
                        ],
                        elapsed_seconds=0.2,
                    ),
                    ExecutedPhase(
                        identifier="post",
                        status=ResultStatus.BLOCKED.value,
                        test_case_groups=[
                            ExecutedTestCaseGroup(
                                identifier="g3",
                                status=ResultStatus.BLOCKED.value,
                                test_cases=blocked_cases,
                            )
                        ],
                        elapsed_seconds=0.0,
                    ),
                ],
            )
        ],
        elapsed_seconds=0.35,
    )

    output = Output(log_file=tmp_path / "huginn.log", force_terminal=True)
    with output.console.capture() as capture:
        output.result(
            RunResultSummary(
                result=run_result,
                results_path="results/run-1/",
                report_path="reports/latest/html/index.html",
            )
        )
    rendered = capture.get()
    assert "Phase Summary" in rendered
    assert "Block" in rendered
    assert "Skip" not in rendered
    assert "N/A" not in rendered
    assert "t-fail" in rendered
    assert "OSPF down" in rendered
    assert "post (3 tests)" in rendered
    assert "t-block-0" not in rendered
    assert "results/run-1/" in rendered


def test_output_result_renders_validation_mapping_and_table(tmp_path: Path) -> None:
    """`Output.result()` renders ValidationResult, mappings, and Rich tables."""
    validation = ValidationResult(
        valid=False,
        scenario_order=["s1"],
        phase_order=["s1.p1"],
        required_brokers=["ssh"],
        test_cases=[
            ValidationCase(
                scenario="s1",
                phase="p1",
                group="g1",
                test_id="t1",
                title="Test 1",
                required_brokers=["ssh"],
                targets=["r1"],
            )
        ],
        warnings=[ValidationIssue(code="unknown_key", message="Unknown key foo")],
        errors=[ValidationIssue(code="validation_error", message="Missing target r9")],
    )
    output = Output(log_file=tmp_path / "huginn.log", force_terminal=True)
    with output.console.capture() as capture:
        output.result(
            ValidationResultSummary(result=validation, results_path="results/")
        )
        output.result({"devices": 4, "tests": 6})
        custom = Table()
        custom.add_column("Col")
        custom.add_row("Val")
        output.result(custom)

    rendered = capture.get()
    assert "Validation Summary" in rendered
    assert "unknown_key" in rendered
    assert "Missing target r9" in rendered
    assert "Validation FAILED" in rendered
    assert "devices" in rendered
    assert "Val" in rendered


def test_render_outcome_bar_segments_and_monochrome() -> None:
    """Outcome bar allocates segments proportionally and drops color when asked."""
    counts = OutcomeCounts(passed=3, failed=1, blocked=1)
    colored = render_outcome_bar(counts, total=6, width=18, no_color=False)
    assert len(colored.plain) == 18
    assert len(colored.spans) >= 3

    mono = render_outcome_bar(counts, total=6, width=18, no_color=True)
    assert len(mono.plain) == 18


@pytest.mark.parametrize(
    ("force_terminal", "expected_prefix"),
    [(True, "✗ Run BLOCKED"), (False, "FAIL Run BLOCKED")],
    ids=["tty", "piped"],
)
def test_output_result_renders_blocked_run_as_non_passing(
    tmp_path: Path,
    force_terminal: bool,
    expected_prefix: str,
) -> None:
    """A run with status BLOCKED renders clearly as blocked, never Run PASS."""
    passed_case = ExecutedTestCase(
        scenario="s1",
        phase="pre",
        group="g1",
        test_id="t-pass",
        title="Pass check",
        status=ResultStatus.PASSED.value,
        elapsed_seconds=0.1,
    )
    blocked_case = ExecutedTestCase(
        scenario="s1",
        phase="pre",
        group="g1",
        test_id="t-abort",
        title="Aborted check",
        status=ResultStatus.BLOCKED.value,
        error="Run aborted by hook 'testbed-lock': Stop",
        block_kind=BlockKind.HOOK_ABORT.value,
    )
    phase = ExecutedPhase(
        identifier="pre",
        status=ResultStatus.BLOCKED.value,
        test_case_groups=[
            ExecutedTestCaseGroup(
                identifier="g1",
                status=ResultStatus.BLOCKED.value,
                test_cases=[passed_case, blocked_case],
            )
        ],
        elapsed_seconds=0.1,
    )
    run_result = RunResult(
        summary=RunSummary(
            status=ResultStatus.BLOCKED.value,
            total=2,
            passed=1,
            failed=0,
            errored=0,
            not_applicable=0,
            skipped=0,
            blocked=1,
        ),
        scenarios=[
            ExecutedScenario(
                identifier="s1",
                status=ResultStatus.BLOCKED.value,
                phases=[phase],
            )
        ],
        elapsed_seconds=0.12,
        aborted=RunAbort(hook="testbed-lock", event="test_case_start", reason="Stop"),
    )

    output = Output(
        log_file=tmp_path / "huginn.log",
        force_terminal=force_terminal,
        no_color=True,
    )
    with output.console.capture() as capture:
        output.result(RunResultSummary(result=run_result, results_path="results/run/"))
    rendered = capture.get()
    assert expected_prefix in rendered
    assert "Run PASS" not in rendered
    assert "✓ Run" not in rendered

    tally = format_phase_tally_line(
        scenario_name="s1",
        phase=phase,
        elapsed=0.1,
        is_terminal=force_terminal,
    ).plain
    assert "BLOCKED" in tally
    assert "Run aborted by hook 'testbed-lock': Stop" in tally


@pytest.mark.parametrize("force_terminal", [True, False], ids=["tty", "non-tty"])
def test_output_result_run_summary_preserves_bracketed_markup(
    tmp_path: Path, force_terminal: bool
) -> None:
    """Run summary and failure/blocked tables render bracketed text verbatim."""
    failure_msg = "[/configure router] [red]Interface [/0/1] down"
    blocked_msg = "[/configure router] [bold]Blocked [/0/1]"
    failed_case = ExecutedTestCase(
        scenario="sc[/1]",
        phase="val[/0/1]",
        group="g1",
        test_id="t-[/0/1]",
        title="Interface check",
        status=ResultStatus.FAILED.value,
        checks=[CheckResult(status=ResultStatus.FAILED.value, message=failure_msg)],
        elapsed_seconds=0.2,
    )
    blocked_case = ExecutedTestCase(
        scenario="sc[/1]",
        phase="post[red]",
        group="g2",
        test_id="t-block-[/0/2]",
        title="Post check",
        status=ResultStatus.BLOCKED.value,
        error=blocked_msg,
    )
    run_result = RunResult(
        summary=RunSummary(
            status=ResultStatus.FAILED.value,
            total=2,
            passed=0,
            failed=1,
            errored=0,
            not_applicable=0,
            skipped=0,
            blocked=1,
        ),
        scenarios=[
            ExecutedScenario(
                identifier="sc[/1]",
                status=ResultStatus.FAILED.value,
                phases=[
                    ExecutedPhase(
                        identifier="val[/0/1]",
                        status=ResultStatus.FAILED.value,
                        test_case_groups=[
                            ExecutedTestCaseGroup(
                                identifier="g1",
                                status=ResultStatus.FAILED.value,
                                test_cases=[failed_case],
                            )
                        ],
                        elapsed_seconds=0.2,
                    ),
                    ExecutedPhase(
                        identifier="post[red]",
                        status=ResultStatus.BLOCKED.value,
                        test_case_groups=[
                            ExecutedTestCaseGroup(
                                identifier="g2",
                                status=ResultStatus.BLOCKED.value,
                                test_cases=[blocked_case],
                            )
                        ],
                        elapsed_seconds=0.0,
                    ),
                ],
            )
        ],
        elapsed_seconds=0.2,
    )

    output = Output(
        log_file=tmp_path / "huginn.log",
        force_terminal=force_terminal,
        no_color=True,
    )
    output.console.width = 240
    with output.console.capture() as capture:
        output.result(RunResultSummary(result=run_result))

    rendered = capture.get()
    assert "sc[/1] / val[/0/1]" in rendered
    assert "sc[/1] / post[red]" in rendered
    assert "t-[/0/1]" in rendered
    assert "post[red] (1 test)" in rendered
    assert failure_msg in rendered
    assert blocked_msg in rendered


@pytest.mark.parametrize("force_terminal", [True, False], ids=["tty", "non-tty"])
def test_output_result_validation_preserves_bracketed_markup(
    tmp_path: Path, force_terminal: bool
) -> None:
    """Validation findings render bracketed warnings and errors verbatim."""
    warning_msg = "[/configure router] [bold]Interface [/0/1] warning"
    error_msg = "[/configure router] [red]Interface [/0/1] error"
    validation = ValidationResult(
        valid=False,
        scenario_order=["s1"],
        phase_order=["s1.p1"],
        required_brokers=["ssh"],
        test_cases=[],
        warnings=[ValidationIssue(code="warn[/0]", message=warning_msg)],
        errors=[ValidationIssue(code="err[red]", message=error_msg)],
    )

    output = Output(
        log_file=tmp_path / "huginn.log",
        force_terminal=force_terminal,
        no_color=True,
    )
    output.console.width = 240
    with output.console.capture() as capture:
        output.result(ValidationResultSummary(result=validation))

    rendered = capture.get()
    assert "warn[/0]" in rendered
    assert "err[red]" in rendered
    assert warning_msg in rendered
    assert error_msg in rendered


def test_output_result_mapping_and_raw_string_preserve_bracketed_markup(
    tmp_path: Path,
) -> None:
    """Mappings, raw string results, and string renderables disable markup parsing."""
    mapping_value = "[/configure router] [red]Interface [/0/1] down"
    raw_result = "[/configure router] [red]Raw [/0/2] output"
    renderable_str = "[/configure router] [bold]Interface [/0/3] status"
    output = Output(
        log_file=tmp_path / "huginn.log",
        force_terminal=True,
        no_color=True,
    )
    output.console.width = 240

    with output.console.capture() as capture:
        output.result({"[/key]": mapping_value})
        output.result(raw_result)
        output.print_renderable(renderable_str)

    rendered = capture.get()
    assert "[/key]" in rendered
    assert mapping_value in rendered
    assert raw_result in rendered
    assert renderable_str in rendered
