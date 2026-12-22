"""Unified console output and logging utilities."""

from __future__ import annotations

import logging
import os
import sys
import threading
from collections import deque
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from time import perf_counter
from types import TracebackType

from rich import box
from rich.console import Console, Group, RenderableType
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.text import Text

from huginn.output_renderers import (
    OutcomeCounts,
    build_progress_renderable,
    format_duration,
    render_result,
)

_LEVEL_STYLES: dict[int, str] = {
    logging.DEBUG: "dim",
    logging.INFO: "blue",
    logging.WARNING: "yellow",
    logging.ERROR: "bold red",
    logging.CRITICAL: "bold red",
}


def _console_log_time(timestamp: datetime) -> Text:
    """Render a timestamp with millisecond precision for console output."""
    return Text(timestamp.strftime("%H:%M:%S.%f")[:-3])


class _SplitLogHandler(logging.Handler):
    """Capture ``huginn`` log records into a bounded buffer for split-panel display."""

    def __init__(
        self,
        *,
        max_lines: int = 12,
        on_record: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._lines: deque[Text] = deque(maxlen=max_lines)
        self._on_record = on_record

    def emit(self, record: logging.LogRecord) -> None:
        """Format and append one log record, notifying the live view."""
        try:
            created = datetime.fromtimestamp(record.created)
            timestamp = created.strftime("%H:%M:%S.%f")[:-3]
            level_style = _LEVEL_STYLES.get(record.levelno, "white")
            line = Text()
            line.append(f"{timestamp} ", style="dim")
            line.append(f"{record.levelname:<7} ", style=level_style)
            line.append(record.getMessage())
            with self._lock:
                self._lines.append(line)
            if self._on_record is not None:
                self._on_record()
        except Exception:  # noqa: BLE001
            self.handleError(record)

    def renderable(self) -> Group:
        """Return a Rich ``Group`` containing the buffered log lines."""
        with self._lock:
            if not self._lines:
                return Group(Text("Waiting for logs...", style="dim"))
            return Group(*list(self._lines))


class ProgressContext:
    """Context manager coordinating Rich progress bars and optional split logs.

    In an interactive TTY (when not in ``legacy_output`` mode), renders live
    stacked progress bars (overall + optional current phase + active parallel
    tasks) and, when ``--show-logs`` is enabled, a Rich ``Live``/``Layout``
    split view with progress pinned on top and scrolling logs below.
    In non-TTY (piped) environments, degrades cleanly to plain-text milestone
    updates without ANSI animations.
    """

    def __init__(
        self,
        output: Output,
        description: str,
        total: int,
        *,
        emit_plain_milestones: bool = True,
        log_panel_lines: int = 12,
    ) -> None:
        """Create a progress context bound to ``output``."""
        self._output = output
        self._lock = threading.RLock()
        self._description = description
        self._total = max(0, total)
        self._counts = OutcomeCounts()
        self._phase_description: str | None = None
        self._phase_total = 0
        self._phase_counts = OutcomeCounts()
        self._running: list[str] = []
        self._started_at = 0.0
        self._emit_plain_milestones = emit_plain_milestones
        self._log_panel_lines = log_panel_lines
        self._live: Live | None = None
        self._split_handler: _SplitLogHandler | None = None
        self._split_active = False

    @property
    def completed(self) -> int:
        """Return the number of completed items tracked by the primary bar."""
        with self._lock:
            return self._counts.completed

    @property
    def is_live(self) -> bool:
        """Return True when a Rich ``Live`` display is actively running."""
        return self._live is not None

    @property
    def is_split_layout(self) -> bool:
        """Return True when the ``Live`` display includes a split log panel."""
        return self._split_active

    def __enter__(self) -> ProgressContext:
        """Start the live progress display or emit a plain-text start line."""
        self._started_at = perf_counter()
        self._prev_progress = self._output._active_progress
        self._output._active_progress = self
        if self._should_use_live():
            self._start_live()
        elif self._emit_plain_milestones and not self._output.legacy_output:
            self._output.status(f"{self._description} (0/{self._total})...")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Stop the live display and restore standard log handlers."""
        if self._live is not None:
            self._stop_live()
        elif self._emit_plain_milestones and not self._output.legacy_output:
            elapsed = format_duration(perf_counter() - self._started_at)
            self._output.status(
                f"{self._description} ({self.completed}/{self._total}) done ({elapsed})"
            )
        self._output._active_progress = getattr(self, "_prev_progress", None)

    def advance(self, amount: int = 1, *, outcome: str | None = None) -> None:
        """Advance the primary progress bar by ``amount``."""
        with self._lock:
            self._counts = self._counts.incremented(outcome, amount)
        self._refresh()

    def update(
        self,
        description: str | None = None,
        *,
        total: int | None = None,
        completed: int | None = None,
    ) -> None:
        """Update the primary bar description, total, or completed count."""
        with self._lock:
            if description is not None:
                self._description = description
            if total is not None:
                self._total = max(0, total)
            if completed is not None:
                self._counts = OutcomeCounts(other=max(0, completed))
        self._refresh()

    def start_phase(self, description: str, total: int) -> None:
        """Activate or reset the secondary (current-phase) progress bar."""
        with self._lock:
            self._phase_description = description
            self._phase_total = max(0, total)
            self._phase_counts = OutcomeCounts()
            self._running.clear()
        self._refresh()

    def advance_phase(
        self,
        amount: int = 1,
        *,
        outcome: str | None = None,
        advance_overall: bool = True,
    ) -> None:
        """Advance the current-phase bar and optionally the overall bar."""
        with self._lock:
            if self._phase_description is not None:
                self._phase_counts = self._phase_counts.incremented(outcome, amount)
            if advance_overall:
                self._counts = self._counts.incremented(outcome, amount)
        self._refresh()

    def finish_phase(self) -> None:
        """Clear the secondary phase bar and active running list."""
        with self._lock:
            self._phase_description = None
            self._phase_total = 0
            self._phase_counts = OutcomeCounts()
            self._running.clear()
        self._refresh()

    def mark_running(self, label: str) -> None:
        """Record a concurrently executing item under the ``Running`` indicator."""
        with self._lock:
            if label not in self._running:
                self._running.append(label)
        self._refresh()

    def mark_finished(self, label: str) -> None:
        """Remove a completed item from the ``Running`` indicator."""
        with self._lock:
            if label in self._running:
                self._running.remove(label)
        self._refresh()

    def build_renderable(self) -> RenderableType:
        """Build the current Rich renderable (plain progress or split Layout)."""
        with self._lock:
            progress_group = build_progress_renderable(
                run_description=self._description,
                run_total=self._total,
                run_counts=self._counts,
                run_elapsed=perf_counter() - self._started_at,
                phase_description=self._phase_description,
                phase_total=self._phase_total,
                phase_counts=self._phase_counts,
                running_items=list(self._running),
                no_color=self._output.no_color,
            )
            has_phase = self._phase_description is not None
            has_running = bool(self._running)

        if not self._split_active or self._split_handler is None:
            return progress_group

        progress_height = 3 + int(has_phase) + int(has_running)
        layout = Layout()
        layout.split_column(
            Layout(
                Panel(
                    progress_group,
                    title="Progress",
                    title_align="left",
                    border_style="cyan",
                    box=box.ROUNDED,
                    padding=(0, 1),
                ),
                name="progress",
                size=progress_height,
            ),
            Layout(
                Panel(
                    self._split_handler.renderable(),
                    title="Logs (--show-logs)",
                    title_align="left",
                    border_style="dim",
                    box=box.ROUNDED,
                    padding=(0, 1),
                ),
                name="logs",
                size=self._log_panel_lines + 2,
            ),
        )
        return layout

    def _should_use_live(self) -> bool:
        """Return True when this progress context should render via Rich Live."""
        return (
            not self._output.legacy_output
            and self._output.console.is_terminal
            and self._output._active_live is None
        )

    def _start_live(self) -> None:
        """Attach Rich Live (and optional split log handler) to the console."""
        if self._output.show_logs:
            self._split_active = True
            self._split_handler = _SplitLogHandler(
                max_lines=self._log_panel_lines,
                on_record=self._refresh,
            )
            self._output._attach_split_log_handler(self._split_handler)
        live = Live(
            self.build_renderable(),
            console=self._output.console,
            refresh_per_second=10,
            transient=True,
        )
        live.start()
        self._live = live
        self._output._active_live = live

    def _stop_live(self) -> None:
        """Detach Rich Live and restore standard console logging."""
        live = self._live
        self._live = None
        if self._output._active_live is live:
            self._output._active_live = None
        if live is not None:
            live.stop()
        if self._split_handler is not None:
            self._output._detach_split_log_handler(self._split_handler)
            self._split_handler = None
        self._split_active = False

    def _refresh(self) -> None:
        """Push the latest renderable into Rich Live when active."""
        live = self._live
        if live is not None:
            live.update(self.build_renderable(), refresh=False)


class Output:
    """Coordinate user-facing console output and diagnostic logging."""

    def __init__(
        self,
        *,
        show_logs: bool = False,
        log_level: str = "INFO",
        log_file: Path | None = None,
        no_color: bool = False,
        legacy_output: bool = False,
        verbose: bool = False,
        force_terminal: bool | None = None,
    ) -> None:
        """Initialize output and logging handlers.

        Args:
            show_logs: Stream logs to stderr in addition to writing file logs.
            log_level: Logger level name (DEBUG/INFO/WARNING/ERROR).
            log_file: Optional explicit file path for logs.
            no_color: Disable ANSI color output even in a TTY.
            legacy_output: Preserve the prior flat timestamped output style.
            verbose: Print a line for every test case (including passing ones).
            force_terminal: Optional Rich terminal override (primarily for tests).
        """
        resolved_no_color = no_color or bool(os.environ.get("NO_COLOR"))
        self.show_logs = show_logs
        self.no_color = resolved_no_color
        self.legacy_output = legacy_output
        self.verbose = verbose
        self._active_live: Live | None = None
        self._active_progress: ProgressContext | None = None
        self._console_log_handler: logging.Handler | None = None

        self.console = Console(
            no_color=resolved_no_color,
            log_time=True,
            log_path=False,
            log_time_format=_console_log_time,
            force_terminal=force_terminal,
        )
        self.error_console = Console(
            stderr=True,
            no_color=resolved_no_color,
            log_time=True,
            log_path=False,
            log_time_format=_console_log_time,
            force_terminal=force_terminal,
        )
        self.logger = logging.getLogger("huginn")
        self.logger.propagate = False
        self.log_file = log_file or Path.cwd() / "huginn.log"
        self._configure_logger(show_logs=show_logs, log_level=log_level)

    @property
    def active_progress(self) -> ProgressContext | None:
        """Return the currently active progress context, if any."""
        return self._active_progress

    @property
    def show_timestamps(self) -> bool:
        """Return True when user-facing console lines should carry timestamps.

        Timestamps are always included in ``legacy_output`` mode, and in
        non-interactive (piped) output. Interactive TTY sessions omit them.
        """
        return self.legacy_output or not self.console.is_terminal

    def status(self, message: str) -> None:
        """Print a neutral status message to stdout."""
        self._emit_line(self.console, message)

    def success(self, message: str) -> None:
        """Print a success message to stdout."""
        self._emit_line(self.console, message, style="green")

    def warning(self, message: str) -> None:
        """Print a warning message to stdout."""
        self._emit_line(self.console, message, style="yellow")

    def error(self, message: str) -> None:
        """Print an error message to stderr."""
        target = (
            self._active_live.console
            if self._active_live is not None
            else self.error_console
        )
        self._emit_line(target, message, style="red")

    def print_renderable(self, renderable: RenderableType) -> None:
        """Print a Rich renderable cleanly, coordinating with any active Live view."""
        target = (
            self._active_live.console if self._active_live is not None else self.console
        )
        if self.show_timestamps and isinstance(renderable, Text):
            now_text = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            prefix = Text(f"{now_text} ", style="dim")
            prefix.append_text(renderable)
            target.print(prefix)
            return
        if isinstance(renderable, str):
            target.print(renderable, markup=False, highlight=False)
            return
        target.print(renderable)

    def progress(
        self,
        description: str,
        total: int,
        *,
        emit_plain_milestones: bool = True,
    ) -> ProgressContext:
        """Create a progress bar context manager."""
        return ProgressContext(
            self,
            description,
            total,
            emit_plain_milestones=emit_plain_milestones,
        )

    def result(self, data: object) -> None:
        """Display structured program output (tables, summaries, renderables)."""
        render_result(self.console, data)

    def log_debug(self, message: str, *args: object) -> None:
        """Write a DEBUG log entry."""
        self.logger.debug(self._append_fields(message), *args)

    def log_debug_fields(self, message: str, **fields: object) -> None:
        """Write a DEBUG log entry with structured key/value fields."""
        self.logger.debug(self._append_fields(message, fields))

    def log_info(self, message: str, *args: object) -> None:
        """Write an INFO log entry."""
        self.logger.info(self._append_fields(message), *args)

    def log_info_fields(self, message: str, **fields: object) -> None:
        """Write an INFO log entry with structured key/value fields."""
        self.logger.info(self._append_fields(message, fields))

    def log_warning(self, message: str, *args: object) -> None:
        """Write a WARNING log entry."""
        self.logger.warning(self._append_fields(message), *args)

    def log_warning_fields(self, message: str, **fields: object) -> None:
        """Write a WARNING log entry with structured key/value fields."""
        self.logger.warning(self._append_fields(message, fields))

    def log_error(self, message: str, *args: object) -> None:
        """Write an ERROR log entry."""
        self.logger.error(self._append_fields(message), *args)

    def log_error_fields(self, message: str, **fields: object) -> None:
        """Write an ERROR log entry with structured key/value fields."""
        self.logger.error(self._append_fields(message, fields))

    def _emit_line(
        self,
        console: Console,
        message: str,
        *,
        style: str | None = None,
    ) -> None:
        """Emit one console message with or without a timestamp prefix."""
        target = (
            self._active_live.console
            if (self._active_live is not None and console is self.console)
            else console
        )
        if self.show_timestamps:
            target.log(message, style=style, markup=False)
        else:
            target.print(message, style=style, markup=False)

    def _attach_split_log_handler(self, handler: _SplitLogHandler) -> None:
        """Redirect console log streaming into the split Live panel."""
        if (
            self._console_log_handler is not None
            and self._console_log_handler in self.logger.handlers
        ):
            self.logger.removeHandler(self._console_log_handler)
        self.logger.addHandler(handler)

    def _detach_split_log_handler(self, handler: _SplitLogHandler) -> None:
        """Remove the split panel handler and restore the stderr RichHandler."""
        if handler in self.logger.handlers:
            self.logger.removeHandler(handler)
        if (
            self._console_log_handler is not None
            and self._console_log_handler not in self.logger.handlers
        ):
            self.logger.addHandler(self._console_log_handler)

    def _append_fields(
        self,
        message: str,
        fields: Mapping[str, object] | None = None,
    ) -> str:
        """Append deterministic key/value fields to a log message."""
        if not fields:
            return message
        serialized = " ".join(
            f"{key}={self._serialize_field_value(value)}"
            for key, value in sorted(fields.items())
        )
        return f"{message} {serialized}"

    def _serialize_field_value(self, value: object) -> str:
        """Serialize one field value into a stable token."""
        if value is None:
            return "none"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return str(value)

        text = str(value)
        if not text:
            return '""'
        if any(character.isspace() for character in text):
            escaped = text.replace('"', '\\"')
            return f'"{escaped}"'
        return text

    def _configure_logger(self, *, show_logs: bool, log_level: str) -> None:
        """Configure logger handlers and level for current process."""
        self.logger.handlers.clear()
        self._console_log_handler = None

        resolved_level = getattr(logging, log_level.upper(), logging.INFO)
        self.logger.setLevel(resolved_level)

        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        # delay=True: create the file on the first record, so runs that log
        # nothing leave no empty log file behind.
        file_handler = logging.FileHandler(self.log_file, encoding="utf-8", delay=True)
        file_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)-8s %(name)s: %(message)s",
            )
        )
        self.logger.addHandler(file_handler)

        if not show_logs:
            return

        try:
            from rich.logging import RichHandler

            console_handler: logging.Handler = RichHandler(
                console=Console(stderr=True, no_color=self.no_color),
                show_time=True,
                show_path=False,
                rich_tracebacks=True,
            )
        except Exception:  # noqa: BLE001
            console_handler = logging.StreamHandler(stream=sys.stderr)

        self._console_log_handler = console_handler
        self.logger.addHandler(console_handler)
