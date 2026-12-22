"""Rich renderers for structured CLI progress bars, tables, and summaries."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rich import box
from rich.console import Console, Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from huginn.enums import ResultStatus

if TYPE_CHECKING:
    from huginn.models import (
        ExecutedPhase,
        ExecutedScenario,
        ExecutedTestCase,
        RunResult,
        RunSummary,
    )
    from huginn.validation import ValidationResult


_STATUS_STYLES: dict[str, tuple[str, str]] = {
    ResultStatus.PASSED.value: ("PASS", "bold green"),
    ResultStatus.FAILED.value: ("FAIL", "bold red"),
    ResultStatus.ERRORED.value: ("ERR", "bold red"),
    ResultStatus.LOST_APPLICABILITY.value: ("LOST", "bold red"),
    ResultStatus.BLOCKED.value: ("BLOCK", "bold yellow"),
    ResultStatus.SKIPPED.value: ("SKIP", "dim"),
    ResultStatus.NOT_APPLICABLE.value: ("N/A", "dim"),
}

_STATUS_WORDS: dict[str, tuple[str, str]] = {
    ResultStatus.PASSED.value: ("PASSED", "bold green"),
    ResultStatus.FAILED.value: ("FAILED", "bold red"),
    ResultStatus.ERRORED.value: ("ERRORED", "bold red"),
    ResultStatus.LOST_APPLICABILITY.value: ("LOST APP.", "bold red"),
    ResultStatus.BLOCKED.value: ("BLOCKED", "bold yellow"),
    ResultStatus.SKIPPED.value: ("SKIPPED", "dim"),
    ResultStatus.NOT_APPLICABLE.value: ("N/A", "dim"),
}

_OPTIONAL_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("errored", "Err", "bold red"),
    ("lost_applicability", "Lost", "bold red"),
    ("blocked", "Block", "yellow"),
    ("skipped", "Skip", "dim"),
    ("not_applicable", "N/A", "dim"),
)

_FAILURE_STATUSES = frozenset(
    {
        ResultStatus.FAILED.value,
        ResultStatus.ERRORED.value,
        ResultStatus.LOST_APPLICABILITY.value,
    }
)


@dataclass(frozen=True)
class RunResultSummary:
    """Wrapper pairing a ``RunResult`` with optional output paths for display."""

    result: RunResult
    results_path: str | None = None
    report_path: str | None = None


@dataclass(frozen=True)
class ValidationResultSummary:
    """Wrapper pairing a ``ValidationResult`` with an optional results path."""

    result: ValidationResult
    results_path: str | None = None


@dataclass(frozen=True)
class OutcomeCounts:
    """Status counts used to color segmented progress bars."""

    passed: int = 0
    failed: int = 0
    errored: int = 0
    lost_applicability: int = 0
    blocked: int = 0
    skipped: int = 0
    not_applicable: int = 0
    other: int = 0

    @property
    def completed(self) -> int:
        """Return total completed items across all outcomes."""
        return (
            self.passed
            + self.failed
            + self.errored
            + self.lost_applicability
            + self.blocked
            + self.skipped
            + self.not_applicable
            + self.other
        )

    @property
    def failure_total(self) -> int:
        """Return count of failed, errored, and lost-applicability outcomes."""
        return self.failed + self.errored + self.lost_applicability

    def incremented(self, outcome: str | None, amount: int = 1) -> OutcomeCounts:
        """Return updated counts with ``amount`` added to ``outcome``."""
        if outcome == ResultStatus.PASSED.value:
            return OutcomeCounts(**{**self.__dict__, "passed": self.passed + amount})
        if outcome == ResultStatus.FAILED.value:
            return OutcomeCounts(**{**self.__dict__, "failed": self.failed + amount})
        if outcome == ResultStatus.ERRORED.value:
            return OutcomeCounts(**{**self.__dict__, "errored": self.errored + amount})
        if outcome == ResultStatus.LOST_APPLICABILITY.value:
            return OutcomeCounts(
                **{
                    **self.__dict__,
                    "lost_applicability": self.lost_applicability + amount,
                }
            )
        if outcome == ResultStatus.BLOCKED.value:
            return OutcomeCounts(**{**self.__dict__, "blocked": self.blocked + amount})
        if outcome == ResultStatus.SKIPPED.value:
            return OutcomeCounts(**{**self.__dict__, "skipped": self.skipped + amount})
        if outcome == ResultStatus.NOT_APPLICABLE.value:
            return OutcomeCounts(
                **{
                    **self.__dict__,
                    "not_applicable": self.not_applicable + amount,
                }
            )
        return OutcomeCounts(**{**self.__dict__, "other": self.other + amount})


def format_duration(seconds: float | None) -> str:
    """Format a duration in seconds for compact terminal display."""
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds:.2f}s"
    minutes, rem = divmod(seconds, 60)
    return f"{int(minutes)}m{rem:04.1f}s"


def render_outcome_bar(
    counts: OutcomeCounts,
    total: int,
    *,
    width: int = 28,
    no_color: bool = False,
) -> Text:
    """Render a segmented progress bar colored by passed/failed/blocked counts."""
    bar = Text()
    if total <= 0:
        bar.append("─" * width, style="dim")
        return bar

    completed = min(counts.completed, total)
    filled = round((completed / total) * width) if completed > 0 else 0
    if completed > 0 and filled == 0:
        filled = 1
    filled = min(filled, width)
    remaining = width - filled

    if no_color or counts.other == completed:
        bar.append("━" * filled, style="bold cyan" if not no_color else "")
        bar.append("─" * remaining, style="dim")
        return bar

    green_n = counts.passed + counts.skipped + counts.not_applicable + counts.other
    red_n = counts.failure_total
    yellow_n = counts.blocked
    green_w, red_w, yellow_w = _allocate_segments(filled, green_n, red_n, yellow_n)
    if green_w:
        bar.append("━" * green_w, style="green")
    if red_w:
        bar.append("━" * red_w, style="red")
    if yellow_w:
        bar.append("━" * yellow_w, style="yellow")
    if remaining:
        bar.append("─" * remaining, style="dim")
    return bar


def _allocate_segments(
    filled: int,
    green_n: int,
    red_n: int,
    yellow_n: int,
) -> tuple[int, int, int]:
    """Split ``filled`` cells across green, red, and yellow segments."""
    total = green_n + red_n + yellow_n
    if filled <= 0 or total <= 0:
        return (0, 0, 0)
    raw = [
        (0, green_n),
        (1, red_n),
        (2, yellow_n),
    ]
    widths = [0, 0, 0]
    for idx, count in raw:
        if count > 0:
            widths[idx] = max(1, round((count / total) * filled))
    # Clamp total segment width to ``filled`` by trimming largest segments first.
    while sum(widths) > filled:
        largest = max(range(3), key=lambda i: widths[i])
        if widths[largest] <= 0:
            break
        widths[largest] -= 1
    while sum(widths) < filled:
        largest = max(range(3), key=lambda i: raw[i][1])
        widths[largest] += 1
    return widths[0], widths[1], widths[2]


def format_run_header(
    *,
    mode: str,
    plan_name: str,
    device_count: int,
    test_count: int,
    is_terminal: bool,
) -> RenderableType:
    """Build the opening header for a ``huginn run`` invocation."""
    header = Text()
    header.append("huginn run", style="bold cyan")
    header.append("  mode=", style="dim")
    header.append(mode, style="bold")
    header.append("  plan=", style="dim")
    header.append(plan_name)
    header.append("  devices=", style="dim")
    header.append(str(device_count))
    header.append("  tests=", style="dim")
    header.append(str(test_count))
    if not is_terminal:
        return header
    return Panel(header, box=box.ROUNDED, border_style="cyan", padding=(0, 1))


def format_test_result_line(
    *,
    test_id: str,
    title: str,
    status: str,
    elapsed_seconds: float | None = None,
    detail: str | None = None,
    is_terminal: bool = True,
) -> Text:
    """Format a single test outcome line for streaming output."""
    label, style = _STATUS_STYLES.get(status, (status.upper(), "white"))
    line = Text("  ")
    if is_terminal:
        line.append(f"{label:<5}", style=style)
    else:
        line.append(f"[{label}]", style=style)
    line.append(f"  {test_id}", style="bold" if status in _FAILURE_STATUSES else "")
    if title and title != test_id:
        line.append(f"  {title}", style="dim")
    if detail:
        detail_style = "red" if status in _FAILURE_STATUSES else "dim"
        line.append(f"  ({detail})", style=detail_style)
    if elapsed_seconds is not None:
        line.append(f"  {format_duration(elapsed_seconds)}", style="dim")
    return line


def format_phase_tally_line(
    *,
    scenario_name: str,
    phase: ExecutedPhase,
    elapsed: float,
    is_terminal: bool = True,
) -> Text:
    """Format a compact one-line summary emitted when a phase completes."""
    cases = _iter_phase_cases(phase)
    counts = Counter(case.status for case in cases)
    word, style = _STATUS_WORDS.get(phase.status, (phase.status.upper(), "white"))
    glyph = _phase_glyph(phase.status, is_terminal=is_terminal)

    line = Text()
    line.append(f"{glyph} ", style=style)
    line.append(f"{scenario_name} / {phase.identifier}", style="bold")
    line.append("  ")
    line.append(word, style=style)

    parts = _tally_parts(counts, total=len(cases))
    if parts:
        line.append("  ")
        line.append(" · ".join(parts), style="dim")
    if phase.status == ResultStatus.BLOCKED.value:
        blocked_reason = next(
            (
                case.error
                for case in cases
                if case.status == ResultStatus.BLOCKED.value and case.error
            ),
            None,
        )
        if blocked_reason:
            line.append(f" — {blocked_reason}", style="dim")
    line.append(f"  ({format_duration(elapsed)})", style="dim")
    return line


def _phase_glyph(status: str, *, is_terminal: bool) -> str:
    """Return a status marker character suited to TTY or piped output."""
    if not is_terminal:
        return "*"
    if status == ResultStatus.PASSED.value:
        return "✓"
    if status in _FAILURE_STATUSES:
        return "✗"
    if status == ResultStatus.BLOCKED.value:
        return "⊘"
    return "▸"


def _tally_parts(counts: Counter[str], *, total: int) -> list[str]:
    """Build compact non-zero count tokens for a phase tally line."""
    parts: list[str] = []
    passed = counts[ResultStatus.PASSED.value]
    if passed or total == 0:
        parts.append(f"{passed}/{total} passed")
    for status_val, label in (
        (ResultStatus.FAILED.value, "failed"),
        (ResultStatus.ERRORED.value, "errored"),
        (ResultStatus.LOST_APPLICABILITY.value, "lost"),
        (ResultStatus.BLOCKED.value, "blocked"),
        (ResultStatus.SKIPPED.value, "skipped"),
        (ResultStatus.NOT_APPLICABLE.value, "n/a"),
    ):
        if counts[status_val]:
            parts.append(f"{counts[status_val]} {label}")
    return parts


def render_result(console: Console, data: object) -> None:
    """Render structured result data to ``console``."""
    from huginn.models import RunResult
    from huginn.validation import ValidationResult

    if isinstance(data, RunResultSummary):
        render_run_result(
            console,
            data.result,
            results_path=data.results_path,
            report_path=data.report_path,
        )
        return
    if isinstance(data, RunResult):
        render_run_result(console, data)
        return
    if isinstance(data, ValidationResultSummary):
        render_validation_result(console, data.result, results_path=data.results_path)
        return
    if isinstance(data, ValidationResult):
        render_validation_result(console, data)
        return
    if isinstance(data, Mapping):
        console.print(_mapping_table(data, is_terminal=console.is_terminal))
        return
    if isinstance(data, str):
        console.print(data, markup=False, highlight=False)
        return
    console.print(data)


def render_run_result(
    console: Console,
    result: RunResult,
    *,
    results_path: str | None = None,
    report_path: str | None = None,
) -> None:
    """Render phase summary table, failure/blocked callout, and run footer."""
    is_terminal = console.is_terminal
    if result.scenarios:
        console.print(_build_phase_summary_table(result, is_terminal=is_terminal))

    issues_table = _build_failures_and_blocked_table(result, is_terminal=is_terminal)
    if issues_table is not None:
        console.print()
        console.print(issues_table)

    console.print()
    console.print(
        _build_run_footer(
            result,
            results_path=results_path,
            report_path=report_path,
            is_terminal=is_terminal,
        )
    )


def _active_optional_columns(summary: RunSummary) -> list[tuple[str, str, str]]:
    """Return optional status columns whose run total is non-zero."""
    return [
        column for column in _OPTIONAL_COLUMNS if getattr(summary, column[0], 0) > 0
    ]


def _build_phase_summary_table(result: RunResult, *, is_terminal: bool) -> Table:
    """Build the phase-level rollup table with dynamic optional columns."""
    optional_cols = _active_optional_columns(result.summary)
    table = Table(
        title="Phase Summary",
        title_justify="left",
        box=box.ROUNDED if is_terminal else box.ASCII,
        border_style="dim",
        header_style="bold",
        expand=is_terminal,
    )
    table.add_column("Scenario / Phase", no_wrap=True)
    table.add_column("Status", justify="center", no_wrap=True)
    table.add_column("Pass", justify="right", style="green", no_wrap=True)
    table.add_column("Fail", justify="right", style="red", no_wrap=True)
    for _attr, heading, style in optional_cols:
        table.add_column(heading, justify="right", style=style, no_wrap=True)
    table.add_column("Time", justify="right", style="dim", no_wrap=True)

    for scenario in result.scenarios:
        for phase in scenario.phases:
            table.add_row(*_phase_summary_row(scenario, phase, optional_cols))

    table.add_section()
    table.add_row(*_run_total_row(result, optional_cols))
    return table


def _phase_summary_row(
    scenario: ExecutedScenario,
    phase: ExecutedPhase,
    optional_cols: list[tuple[str, str, str]],
) -> list[str | Text]:
    """Build one table row for a single executed phase."""
    cases = _iter_phase_cases(phase)
    counts = Counter(case.status for case in cases)
    word, style = _STATUS_WORDS.get(phase.status, (phase.status.upper(), "white"))
    row: list[str | Text] = [
        Text(f"{scenario.identifier} / {phase.identifier}"),
        Text(word, style=style),
        _count_cell(counts[ResultStatus.PASSED.value], "green"),
        _count_cell(counts[ResultStatus.FAILED.value], "bold red"),
    ]
    for attr, _heading, col_style in optional_cols:
        row.append(_count_cell(counts[attr], col_style))
    elapsed = _phase_elapsed(phase, cases)
    row.append(format_duration(elapsed))
    return row


def _run_total_row(
    result: RunResult,
    optional_cols: list[tuple[str, str, str]],
) -> list[str | Text]:
    """Build the footer total row for the phase summary table."""
    summary = result.summary
    word, style = _STATUS_WORDS.get(summary.status, (summary.status.upper(), "white"))
    row: list[str | Text] = [
        Text(f"Total ({summary.total} tests)", style="bold"),
        Text(word, style=style),
        _count_cell(summary.passed, "bold green"),
        _count_cell(summary.failed, "bold red"),
    ]
    for attr, _heading, col_style in optional_cols:
        row.append(_count_cell(getattr(summary, attr, 0), f"bold {col_style}".strip()))
    row.append(Text(format_duration(result.elapsed_seconds), style="bold"))
    return row


def _count_cell(value: int, style: str) -> Text:
    """Format a numeric count cell, dimming zeroes."""
    return Text(str(value), style=style if value > 0 else "dim")


def _phase_elapsed(
    phase: ExecutedPhase,
    cases: list[ExecutedTestCase],
) -> float | None:
    """Return explicit phase wall-clock time or fall back to summed test times."""
    if phase.elapsed_seconds is not None:
        return phase.elapsed_seconds
    times = [c.elapsed_seconds for c in cases if c.elapsed_seconds is not None]
    if not times:
        return None
    return sum(times)


def _build_failures_and_blocked_table(
    result: RunResult,
    *,
    is_terminal: bool,
) -> Table | None:
    """Build a callout table for failures and collapsed blocked phases."""
    rows = _collect_issue_rows(result)
    if not rows:
        return None
    table = Table(
        title="Failures & Blocked",
        title_justify="left",
        box=box.SIMPLE_HEAD if is_terminal else box.ASCII,
        header_style="bold",
        expand=is_terminal,
    )
    table.add_column("Status", no_wrap=True)
    table.add_column("Test / Phase", style="bold", no_wrap=True)
    table.add_column("Phase", style="cyan", no_wrap=True)
    table.add_column("Detail")
    for row in rows:
        table.add_row(*row)
    return table


def _collect_issue_rows(result: RunResult) -> list[tuple[Text, Text, Text, Text]]:
    """Collect individual failure rows and one collapsed row per blocked phase."""
    rows: list[tuple[Text, Text, Text, Text]] = []
    for scenario in result.scenarios:
        for phase in scenario.phases:
            cases = _iter_phase_cases(phase)
            if cases and all(c.status == ResultStatus.BLOCKED.value for c in cases):
                reason = cases[0].error or "Blocked"
                noun = "test" if len(cases) == 1 else "tests"
                label = f"{phase.identifier} ({len(cases)} {noun})"
                rows.append(
                    (
                        Text("BLOCKED", style="bold yellow"),
                        Text(label),
                        Text(phase.identifier),
                        Text(reason),
                    )
                )
                continue
            for case in cases:
                is_issue = (
                    case.status in _FAILURE_STATUSES
                    or case.status == ResultStatus.BLOCKED.value
                )
                if is_issue:
                    fallback = (case.status.upper(), "white")
                    word, style = _STATUS_WORDS.get(case.status, fallback)
                    rows.append(
                        (
                            Text(word, style=style),
                            Text(case.test_id),
                            Text(phase.identifier),
                            Text(_case_issue_detail(case)),
                        )
                    )
    return rows


def _case_issue_detail(case: ExecutedTestCase) -> str:
    """Build a concise single-line detail string for a failing or blocked test."""
    if case.error:
        return case.error
    failed_checks = [
        check.message
        for check in case.checks
        if check.status in _FAILURE_STATUSES and check.message
    ]
    if failed_checks:
        extra = f" (+{len(failed_checks) - 1} more)" if len(failed_checks) > 1 else ""
        return f"{failed_checks[0]}{extra}"
    return case.title


def _build_run_footer(
    result: RunResult,
    *,
    results_path: str | None,
    report_path: str | None,
    is_terminal: bool,
) -> RenderableType:
    """Build the final status banner or single-line summary for a run."""
    status = result.summary.status
    word, style = _STATUS_WORDS.get(status, (status.upper(), "white"))
    passed = status in {
        ResultStatus.PASSED.value,
        ResultStatus.SKIPPED.value,
        ResultStatus.NOT_APPLICABLE.value,
    }
    glyph = ("✓" if passed else "✗") if is_terminal else ("OK" if passed else "FAIL")
    border = "green" if passed else "red"

    footer = Text()
    footer.append(f"{glyph} Run {word}", style=style)
    if result.elapsed_seconds is not None:
        footer.append(f" in {format_duration(result.elapsed_seconds)}", style="dim")
    if results_path:
        footer.append("   Results: ", style="dim")
        footer.append(results_path)
    if report_path:
        footer.append("   Report: ", style="dim")
        footer.append(report_path, style="underline cyan" if is_terminal else "")
    if not is_terminal:
        return footer
    return Panel(footer, box=box.ROUNDED, border_style=border, padding=(0, 1))


def render_validation_result(
    console: Console,
    result: ValidationResult,
    *,
    results_path: str | None = None,
) -> None:
    """Render structured validation summary table, findings, and status banner."""
    is_terminal = console.is_terminal
    summary = Table(
        title="Validation Summary",
        title_justify="left",
        box=box.ROUNDED if is_terminal else box.ASCII,
        border_style="dim",
        header_style="bold",
        expand=is_terminal,
    )
    summary.add_column("Check")
    summary.add_column("Count", justify="right", style="cyan")
    summary.add_column("Status", justify="center")
    summary.add_row(
        "Scenarios / Phases",
        f"{len(result.scenario_order)} / {len(result.phase_order)}",
        Text("OK", style="green"),
    )
    summary.add_row(
        "Test cases resolved",
        str(len(result.test_cases)),
        Text("OK", style="green"),
    )
    warn_status = (
        Text("WARNING", style="bold yellow")
        if result.warnings
        else Text("OK", style="green")
    )
    summary.add_row(
        "Warnings",
        str(len(result.warnings)),
        warn_status,
    )
    summary.add_row(
        "Errors",
        str(len(result.errors)),
        Text("ERROR", style="bold red") if result.errors else Text("OK", style="green"),
    )
    console.print(summary)

    if is_terminal:
        findings = _build_validation_findings_table(result, is_terminal=True)
        if findings is not None:
            console.print()
            console.print(findings)
    elif result.warnings or result.errors:
        console.print()
        for warning in result.warnings:
            console.print(
                f"WARNING [{warning.code}]: {warning.message}",
                markup=False,
                soft_wrap=True,
            )
        for error in result.errors:
            console.print(
                f"ERROR [{error.code}]: {error.message}",
                markup=False,
                soft_wrap=True,
            )

    console.print()
    console.print(
        _build_validation_footer(
            result,
            results_path=results_path,
            is_terminal=is_terminal,
        )
    )


def _build_validation_findings_table(
    result: ValidationResult,
    *,
    is_terminal: bool,
) -> Table | None:
    """Build a findings table listing validation warnings and errors."""
    if not result.warnings and not result.errors:
        return None
    table = Table(
        title="Validation Findings",
        title_justify="left",
        box=box.SIMPLE_HEAD if is_terminal else box.ASCII,
        header_style="bold",
        expand=is_terminal,
    )
    table.add_column("Severity", no_wrap=True)
    table.add_column("Code", no_wrap=True)
    table.add_column("Message")
    for warning in result.warnings:
        table.add_row(
            Text("WARNING", style="bold yellow"),
            Text(warning.code, style="yellow"),
            Text(warning.message),
        )
    for error in result.errors:
        table.add_row(
            Text("ERROR", style="bold red"),
            Text(error.code, style="red"),
            Text(error.message),
        )
    return table


def _build_validation_footer(
    result: ValidationResult,
    *,
    results_path: str | None,
    is_terminal: bool,
) -> RenderableType:
    """Build the final validation pass/fail banner."""
    if is_terminal:
        glyph = "✓" if result.valid else "✗"
    else:
        glyph = "OK" if result.valid else "FAIL"
    word = "PASSED" if result.valid else "FAILED"
    style = "bold green" if result.valid else "bold red"
    border = "green" if result.valid else "red"

    footer = Text()
    footer.append(f"{glyph} Validation {word}", style=style)
    footer.append(
        f" ({len(result.warnings)} warning(s), {len(result.errors)} error(s))",
        style="dim",
    )
    if results_path:
        footer.append(f"   Artifacts: {results_path}", style="dim")
    if not is_terminal:
        return footer
    return Panel(footer, box=box.ROUNDED, border_style=border, padding=(0, 1))


def _mapping_table(data: Mapping[object, object], *, is_terminal: bool) -> Table:
    """Render an arbitrary key/value mapping as a compact Rich table."""
    table = Table(
        box=box.ROUNDED if is_terminal else box.ASCII,
        border_style="dim",
        header_style="bold",
    )
    table.add_column("Field", style="bold")
    table.add_column("Value")
    for key, value in data.items():
        table.add_row(Text(str(key)), Text(str(value)))
    return table


def _iter_phase_cases(phase: ExecutedPhase) -> list[ExecutedTestCase]:
    """Return every executed test case inside ``phase`` in order."""
    return [
        test_case for group in phase.test_case_groups for test_case in group.test_cases
    ]


def build_progress_renderable(
    *,
    run_description: str,
    run_total: int,
    run_counts: OutcomeCounts,
    run_elapsed: float,
    phase_description: str | None,
    phase_total: int,
    phase_counts: OutcomeCounts,
    running_items: list[str],
    no_color: bool,
) -> Group:
    """Build stacked progress bars (overall, optional phase, active tests)."""
    lines: list[RenderableType] = [
        _progress_bar_line(
            description=run_description,
            counts=run_counts,
            total=run_total,
            elapsed=run_elapsed,
            no_color=no_color,
        )
    ]
    if phase_description is not None:
        lines.append(
            _progress_bar_line(
                description=phase_description,
                counts=phase_counts,
                total=phase_total,
                elapsed=None,
                no_color=no_color,
                indent="  ",
            )
        )
    if running_items:
        lines.append(_running_items_line(running_items))
    return Group(*lines)


def _progress_bar_line(
    *,
    description: str,
    counts: OutcomeCounts,
    total: int,
    elapsed: float | None,
    no_color: bool,
    indent: str = "",
) -> Text:
    """Format one horizontal progress bar line with counters and elapsed time."""
    line = Text(indent)
    line.append(f"{description}  ", style="bold" if not indent else "cyan")
    line.append_text(render_outcome_bar(counts, total, width=28, no_color=no_color))
    completed = min(counts.completed, total) if total > 0 else counts.completed
    line.append(f"  {completed}/{total}", style="bold")
    tallies = _bar_tallies(counts)
    if tallies:
        line.append("  ")
        line.append_text(tallies)
    if elapsed is not None:
        line.append(f"  {format_duration(elapsed)}", style="dim")
    return line


def _bar_tallies(counts: OutcomeCounts) -> Text | None:
    """Build compact colored outcome counters beside a progress bar."""
    parts: list[tuple[str, str]] = []
    if counts.passed:
        parts.append((f"{counts.passed} passed", "green"))
    if counts.failure_total:
        parts.append((f"{counts.failure_total} failed", "red"))
    if counts.blocked:
        parts.append((f"{counts.blocked} blocked", "yellow"))
    if not parts:
        return None
    text = Text()
    for idx, (label, style) in enumerate(parts):
        if idx > 0:
            text.append(" · ", style="dim")
        text.append(label, style=style)
    return text


def _running_items_line(running_items: list[str], *, max_shown: int = 3) -> Text:
    """Format currently executing parallel test IDs beneath the progress bars."""
    shown = running_items[:max_shown]
    overflow = len(running_items) - len(shown)
    line = Text("  Running: ", style="dim")
    line.append(", ".join(shown))
    if overflow > 0:
        line.append(f" (+{overflow} more)", style="dim")
    return line
