# Output and Logging Design

This document describes the design for Huginn's unified output and logging system using the Rich library.

## Implementation Status

| Component                                                                     | Status                               |
| ----------------------------------------------------------------------------- | ------------------------------------ |
| Two-stream separation (console vs logging)                                    | Implemented                          |
| `Output` class with `status()`, `success()`, `warning()`, `error()`           | Implemented                          |
| Logging methods (`log_debug()`, `log_info()`, `log_warning()`, `log_error()`) | Implemented                          |
| Structured field logging (`log_debug_fields()`, `log_info_fields()`, etc.)    | Implemented (beyond original design) |
| Python `logging` hierarchy with `huginn` parent logger                        | Implemented                          |
| File handler (always writes to log file)                                      | Implemented                          |
| `RichHandler` (conditional on `--show-logs`)                                  | Implemented                          |
| CLI flags: `--debug`, `--log-level`, `--show-logs`, `--log-file`              | Implemented                          |
| Dependency injection via `Context` (not a singleton)                          | Implemented                          |
| Progress bars via `Output.progress()`                                         | Implemented                          |
| `Output.result()` for structured result display                               | Implemented                          |
| Rich `Live`/`Layout` for combined progress + log panel                        | Implemented                          |
| `--no-color` CLI flag and `NO_COLOR` support                                  | Implemented                          |
| `--verbose` flag and `--legacy-output` compatibility mode                     | Implemented                          |

## Overview

Huginn separates output into two distinct streams with different purposes and audiences:

1. **Console Output** - The application's user interface
2. **Logging** - Diagnostic trace for troubleshooting

These are parallel streams, not the same thing at different verbosity levels. They serve fundamentally different purposes and can be controlled independently.

## Console Output

**Audience:** End users running the tool

**Purpose:** Progress updates, status messages, and results

**Examples:**

- "Connecting to devices (3/10)..."
- "Test `test_ospf_neighbors` running..."
- "Phase 1 complete: 15/15 passed"
- "All tests passed"

Console output uses Rich for aesthetically pleasing display including:

- Colored status messages (green for success, yellow for warnings, red for errors)
- Stacked progress bars for device connections and run/phase test execution
- Formatted tables and callouts for run and validation summaries
- Clean TTY output without timestamp clutter (timestamps appear automatically when piped, and always in `--legacy-output` mode)

## Logging

**Audience:** Developers and test engineers debugging issues

**Purpose:** Detailed execution record for troubleshooting

**Examples:**

- "SSH attempt to 192.168.1.5, retry 2/3, timeout=30s"
- "Executing `show ip ospf neighbor`, response_time=1.2s"
- "Parsing output with pattern X, matched 15 lines"
- "Cache hit for command `show version` on device router-01"

Logging uses Python's standard `logging` module and goes to a file by default. Even INFO-level logs are considered internal detail primarily meant for troubleshooting - users may run tests all day without needing to look at them.

## Default Behavior

```txt
┌─────────────────────────────────────────────────────────────┐
│                     Console (Rich)                          │
│  - Status messages, colored pass/fail indicators            │
│  - Displayed to user via stdout                             │
└─────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────┐
│                     Log File                                │
│  - Detailed diagnostic information                          │
│  - Written to file (e.g., huginn.log)                       │
│  - Not shown to user unless requested                       │
└─────────────────────────────────────────────────────────────┘
```

By default:

- Console output goes to stdout via Rich
- Logs go to file only
- Users see a clean, focused interface
- The log file is created when the first record is written, so a run that logs nothing (such as a usage error) leaves no empty `huginn.log` behind

## CLI Options

Log level and log destination are controlled independently:

| Flag                | Effect                                                               |
| ------------------- | -------------------------------------------------------------------- |
| `--debug`           | Sets log level to DEBUG (logs still go to file)                      |
| `--log-level=LEVEL` | Sets log level to specified level (DEBUG, INFO, WARNING, ERROR)      |
| `--show-logs`       | Streams logs to console in addition to file                          |
| `--log-file=PATH`   | Path to log file (default: `./huginn.log`)                           |
| `--no-color`        | Disables ANSI colors even in a TTY (also honors `NO_COLOR`)          |
| `--verbose`         | Prints a status line for every test case on `run`, including passes  |
| `--legacy-output`   | Reverts to the prior flat timestamped status-line output for scripts |

**Examples:**

```bash
# Default: Rich console output, INFO logs to file
huginn run --testbed testbed.yaml --plan test_plan.yaml

# Verbose logging to file, console unchanged
huginn run --debug --testbed testbed.yaml --plan test_plan.yaml

# Show logs in console at INFO level
huginn run --show-logs --testbed testbed.yaml --plan test_plan.yaml

# Show DEBUG logs in console (for deep troubleshooting)
huginn run --show-logs --debug --testbed testbed.yaml --plan test_plan.yaml
```

The `--show-logs` flag is additive - logs always go to file, and the flag additionally streams them to the console (via stderr).

## Console Layout with Logs

When `--show-logs` is enabled in an interactive TTY (and `--legacy-output` is not set), active progress contexts use Rich's `Live` display with a `Layout` to present logs in a dedicated scrolling panel beneath the progress bars:

```txt
┌─ Progress ────────────────────────────────────────────────────┐
│ Connecting to devices [████████████████────────] 8/10         │
│ Current: Establishing SSH to router-09                        │
└───────────────────────────────────────────────────────────────┘
┌─ Logs ────────────────────────────────────────────────────────┐
│ 14:23:01 INFO  SSH to 192.168.1.5 established                 │
│ 14:23:02 INFO  SSH to 192.168.1.6 established                 │
│ 14:23:03 DEBUG Sending keepalive to router-01                 │
│ 14:23:03 INFO  SSH to 192.168.1.7 established                 │
│ ...                                                           │
└───────────────────────────────────────────────────────────────┘
```

This layout maintains:

- A fixed progress section at the top (showing overall run progress, current phase progress, and active parallel tests under `Running`)
- A scrolling log panel below

The log panel only appears when `--show-logs` is set in a TTY. When stdout is piped or `--legacy-output` is enabled, `--show-logs` falls back to interleaved `RichHandler` output on stderr.

## Output Class Interface

A unified `Output` class coordinates both streams:

```python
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
    ) -> None: ...

    # Console output methods (always displayed)
    def status(self, message: str) -> None:
        """Print a neutral status message to stdout."""
        ...

    def success(self, message: str) -> None:
        """Print a success message to stdout (green)."""
        ...

    def warning(self, message: str) -> None:
        """Print a warning message to stdout (yellow)."""
        ...

    def error(self, message: str) -> None:
        """Print an error message to stderr (red)."""
        ...

    def progress(
        self,
        description: str,
        total: int,
        *,
        emit_plain_milestones: bool = True,
    ) -> ProgressContext:
        """Create a progress bar context manager."""
        ...

    def result(self, data: object) -> None:
        """Display structured program output/results."""
        ...

    # Logging methods (file by default, console with --show-logs)
    def log_debug(self, message: str, *args: object) -> None: ...
    def log_info(self, message: str, *args: object) -> None: ...
    def log_warning(self, message: str, *args: object) -> None: ...
    def log_error(self, message: str, *args: object) -> None: ...

    # Structured field logging (appends key=value pairs to message)
    def log_debug_fields(self, message: str, **fields: object) -> None: ...
    def log_info_fields(self, message: str, **fields: object) -> None: ...
    def log_warning_fields(self, message: str, **fields: object) -> None: ...
    def log_error_fields(self, message: str, **fields: object) -> None: ...
```

### Progress and Structured Result Helpers

`Output.progress(description, total)` returns a `ProgressContext` supporting `advance()`, `update()`, secondary phase bars (`start_phase()`, `advance_phase()`, `finish_phase()`), and concurrent test tracking (`mark_running()`, `mark_finished()`).

`Output.result(data)` renders `RunResult`, `ValidationResult`, mappings, and Rich renderables into tables and status banners. Phase summary tables always display `Pass` and `Fail` columns and add `Err`, `Lost`, `Block`, `Skip`, and `N/A` only when non-zero; fully blocked phases collapse to a single row in the failures callout.

## Instance Management

The `Output` class is **not** a singleton. Instead, a single instance is created at framework startup and shared via dependency injection through the `Context` object.

**Why not a singleton:**

- Singletons make testing difficult (hard to substitute mocks)
- Global state complicates multiprocessing scenarios
- Dependency injection is more explicit about what a component needs

**How it works:**

```python
# Framework startup (in CLI/runner)
output = Output(
    show_logs=args.show_logs,
    log_level=args.log_level,
    log_file=args.log_file,
)

# Output is attached to Context, passed to all tests
context = Context(
    output=output,
    broker=broker,
    # ... other context fields
)


# Tests access output through context
class MyTest(TestCase):
    async def test(self, context: Context) -> None:
        if context.output is not None:
            context.output.status("Checking OSPF neighbors...")
            context.output.log_info("Querying device for OSPF state")
```

`Context.output` is typed `Output | None`. The runner always sets it during `huginn run`, but a `Context` built elsewhere, such as in a unit test, may leave it as `None`, so jobs should check before using it.

This pattern matches `ConnectionBroker` - a single shared instance injected via context rather than global state. All tests share the same `Output` instance, ensuring coordinated access to the console and log file without the downsides of a singleton.

## Logger Integration

The `Output` class configures its handlers on the `huginn` logger, so only loggers named `huginn` or `huginn.<something>` write to the log file and the `--show-logs` console.

### How It Works

The `Output` class configures handlers on the `huginn` parent logger. Child loggers inherit these handlers:

```python
class Output:
    def _configure_logger(self, *, show_logs: bool, log_level: str) -> None:
        self.logger = logging.getLogger("huginn")
        self.logger.propagate = False
        self.logger.setLevel(getattr(logging, log_level.upper()))

        # Always add file handler
        file_handler = logging.FileHandler(self.log_file, encoding="utf-8")
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s")
        )
        self.logger.addHandler(file_handler)

        # Conditionally add Rich console handler
        if show_logs:
            from rich.logging import RichHandler

            console_handler = RichHandler(
                console=Console(stderr=True),
                show_time=True,
                show_path=False,
                rich_tracebacks=True,
            )
            self.logger.addHandler(console_handler)
```

### Logger Hierarchy

```txt
huginn                          <- Output configures handlers here
├── huginn.hooks                <- Inherits handlers
├── huginn.plugin_registry      <- Inherits handlers
└── huginn.jobs.verify_ospf     <- A job logger named under huginn
```

Most framework messages are written through `Output` methods to the `huginn` logger itself. The only framework modules that create their own `logging.getLogger(__name__)` loggers are `huginn.hooks` and `huginn.plugin_registry`.

A logger named anywhere else does not inherit these handlers, and because `huginn` sets `propagate = False`, nothing configured on `huginn` is applied to it. This includes the default `logging.getLogger(__name__)` in a job module:

- A job loaded by file path (`jobs/iosxe/ospf/verify_neighbor_state.py`) is imported as `huginn_user_job_<stem>`, so `__name__` is `huginn_user_job_verify_neighbor_state`.
- A job loaded by module path keeps its package name, such as `acme_jobs.ospf.verify_neighbor_state`.

Records from these loggers never reach `huginn.log`. With no handler configured anywhere, Python's fallback handler prints records at WARNING and above to stderr and drops the rest.

### Test Author Experience

Test authors have two ways to get diagnostics into the log file: call the `context.output.log_*` methods, or create a standard Python logger with a name under `huginn`:

```python
import logging

logger = logging.getLogger("huginn.jobs.verify_bgp_peers")


class VerifyBgpPeers(TestCase):
    async def test(self, context: Context) -> None:
        logger.debug("Starting BGP peer verification")

        for device in context.targets:
            logger.info("Checking BGP peers on %s", device.name)
            result = await context.broker.execute(device, "show ip bgp summary")
            logger.debug("Raw output: %s...", result.output[:200])

            # Use context.output for user-facing messages
            if context.output is not None:
                context.output.status(f"Verified {device.name}: 5 peers established")
```

- `logger.*` calls on a `huginn.*` logger, and `context.output.log_*` calls, go to file (and console if `--show-logs`)
- `context.output.status()` and the other console methods go to the Rich console (always)

This separation remains clear: logging for diagnostics, output for user interface.

## Implementation Notes

### Rich Integration

- Use `rich.console.Console` for all console output
- Use `rich.logging.RichHandler` for styled log output when `--show-logs` is enabled
- Rich auto-detects TTY and degrades gracefully for piped output

### Thread Safety

Both Rich's Console and Python's logging are thread-safe, which is important for parallel test execution where multiple tests may emit output concurrently.

### TTY Detection and Graceful Degradation

When stdout is not a TTY (e.g., piped to a file or another process):

- Rich automatically disables colors and animations
- Console lines include millisecond timestamps (`HH:MM:SS.mmm`)
- Progress bars degrade to plain-text milestone updates
- Tables use ASCII borders and validation findings print as unwrapped lines

When `--no-color` (or `NO_COLOR`) is set in an interactive TTY, colors are disabled while live progress bars and box borders remain active (and timestamps stay omitted). Pass `--legacy-output` (or set `HUGINN_LEGACY_OUTPUT=true` / `legacy_output = true` in `[tool.huginn]`) to opt into the prior flat timestamped output stream.

### Structured Logging

For production use cases, consider supporting structured logging (JSON) to the log file while keeping Rich formatting for console display. This enables log aggregation and analysis tools.

```python
# Future consideration
huginn run --log-format=json --log-file=huginn.json
```

## Design Rationale

### Why Separate Streams?

Traditional approaches often conflate logging levels with user output:

- "Use INFO for user messages, DEBUG for internal details"
- This breaks down because a user-facing progress message and a diagnostic log entry can both be INFO-level

By separating the streams entirely:

- Console output is purely for user experience
- Logging is purely for diagnostics
- Each can be controlled independently
- The mental model is cleaner

### Why Rich?

- Provides modern, aesthetically pleasing terminal output
- Handles terminal capabilities detection automatically
- Includes progress bars, tables, syntax highlighting, and more
- Has a `RichHandler` for styled logging output
- Actively maintained and widely used

### Why Additive `--show-logs`?

Logs always go to file because:

- Users may want to review logs after the fact
- Log files can be attached to bug reports
- There's no performance benefit to skipping file writes

The `--show-logs` flag adds console output for real-time visibility during troubleshooting, without removing the persistent log file.

## Related Documents

- [Architecture](../design/architecture.md): Overall framework architecture
- [Configuration](../reference/configuration.md): Configuration file format
