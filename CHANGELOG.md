# Changelog

All notable changes to Huginn are documented in this file.

<!-- towncrier release notes start -->

## 0.11.2 - 2026-12-24

### Fixed

- Learning now runs `gather_observations()` for operator-based volatile checks and reports a device with nothing to observe as not applicable, so `huginn prune` can remove it. Such checks used to pass learning on every device that accepted the command. In testing, a device missing from the learned parameters is compared with the check's default operator instead of always passing. ([#424](https://github.com/ChartinoLabs/Huginn/pull/424))


## 0.11.1 - 2026-12-22

### Fixed

- Read durations that abbreviate their units, such as the `0 days 01 hrs 10 min 31 sec` uptime on Cisco SD-WAN controllers. Only the days were counted, so an uptime check missed a reboot within the same day.

## 0.11.0 - 2026-12-22

### Added

- Overhauled CLI output with stacked progress bars (`Output.progress()`), structured summary tables and failure callouts (`Output.result()`), a Rich `Live`/`Layout` split panel for `--show-logs`, `--no-color` / `NO_COLOR` support across all commands, `--verbose` on `run`, and `--legacy-output` opt-in for the prior flat timestamped output style. ([#79](https://github.com/ChartinoLabs/Huginn/pull/79))

### Changed

- Some runs that passed on 0.10.1 can now fail or be reported as blocked or skipped. Volatile checks fail when something they tracked disappears, and aborted hooks and runs with nothing passing no longer count as passed.

### Fixed

- Volatile checks now report a series that was observed earlier in the run but is missing now, instead of passing without mentioning it. The result is `FAILED`, or `INFO` under the `any` operator, and repeats until the series returns. ([#293](https://github.com/ChartinoLabs/Huginn/pull/293))
- Disabled Rich markup parsing for raw device output in `huginn execute` and dynamic table cells in `huginn run` and `huginn validate` so bracketed strings such as `[/configure router]` render verbatim instead of raising `MarkupError`.
- Fix LearningTestCase N/A reason matching to require a delimiter boundary after the device name so similarly prefixed devices like leaf-1 and leaf-10 do not collide.
- Fixed Netmiko host-key verification so setting `ssh_known_hosts_file` to a file path pins verification to that file instead of letting `~/.ssh/known_hosts` take precedence, and `auth_strict_key: false` skips loading host-key files by default.
- Fixed Netmiko interactive SSH commands to disable command echo verification for hidden inputs, escape literal prompt metacharacters, treat empty prompt expectations as the default device prompt, and translate `timeout_ops` to `read_timeout`.
- Fixed RuntimeBroker single-flight command and connection handling so cancelled waiters no longer poison subsequent calls or cancel siblings, cache invalidation prevents stale in-flight writes, and cache hits return isolated copies marked as cached.
- Fixed `HTTPBroker` misclassifying `aiohttp` total request timeouts as `OperationError` or `ConnectionError` instead of `TimeoutError` across GET, edit, and APIC login requests.
- Fixed `NETCONFBroker` silently succeeding on `<rpc-error>` responses in `execute`, `get`, `lock`, `unlock`, `commit`, and `discard_changes`, and raised `TimeoutError` consistently on `ScrapliTimeout` across datastore operations.
- Fixed `execute_commands()` to connect each device only to the brokers its specs request and to run connections and command executions concurrently across devices and brokers while preserving deterministic output order.
- Fixed `huginn import` and `plan_writer` to discover group and scenario files recursively, batch YAML reads and writes for target updates and group creation, and avoid corrupting targets when multiple test cases share the same job.
- Fixed `huginn prune` to scope full-test pruning per test case group and aggregate applicability across all executions of multi-group test cases so passing tests in other groups are preserved.
- Fixed learning-mode execution caching to key by resolved target devices, skip caching SKIPPED and ERRORED outcomes, and reject conflicting non-empty target sets for the same test ID both during validation and at runtime.
- Fixed status rollup so mid-run `HookAbort` blocks roll up to `blocked` instead of `passed`, and mixed `skipped` and `not_applicable` outcomes with no passing tests or checks roll up to `skipped` instead of `passed`.
- Fixed test plan filtering so groups and test cases belonging only to excluded scenarios or phases are pruned before validation and execution.
- Fixed transport and session leaks in `SSHBroker`, `NETCONFBroker`, and `HTTPBroker` on failed open, disconnect errors, repeat connect calls, and wedged Scrapli reconnects.
- Register file-based job modules in sys.modules under unique path-derived names so jobs using `from __future__ import annotations` and `@dataclass` load without crashing or colliding across directories.
- Run SD-WAN controller (`viptela`) commands with `| nomore`: they still paged long output after `paginate false`, so commands such as `show control local-properties` timed out.
- Sanitized rendered Markdown in HTML test-case detail reports with `nh3` to prevent stored XSS from untrusted metadata content.
- Validated test plan identifiers (`test_id`, `group_id`, `phase_name`, `scenario_id`, and CLI `--group`) and enforced directory containment when reading or writing parameter and plan files to prevent path traversal and crashes.

### Internal

- Standardized the documentation style guide across Huginn and Muninn.

## 0.10.1 - 2026-12-16

### Fixed

- The SSH broker adds `| nomore` to commands sent to `os: ise`, because the ISE CLI still pages some output after `terminal length 0`.

## 0.10.0 - 2026-12-15

### Added

- The SSH broker connects to Cisco SD-WAN controllers and vEdge routers (`os: viptela`) and to the Cisco ISE admin CLI (`os: ise`).
- `gather_state` can return devices it couldn't read under `errors` (device name to message). Each is reported as ERRORED, so learning no longer reports "passed" when a device was unreadable, while the other devices are still learned and compared. Errored devices are no longer reported as not applicable.

### Fixed

- `parse_duration_seconds` returns `None` instead of `0` for a duration it can't parse, and `apply_operator` fails any comparison with `None` on either side. Before, an unreadable uptime passed `lt` and `lte`, and passed `gte` when both values were unreadable. `Observation.value` is now `int | None`. ([#292](https://github.com/ChartinoLabs/Huginn/pull/292))
- Learning reports passed, with "Learned parameters saved successfully", when it saved parameters for some devices and others had no data. Before, it reported not_applicable whenever every other result was not applicable, as if nothing had been learned.

## 0.9.0 - 2026-12-14

### Added

- The HTTP broker logs in to devices with `os: apic` and renews the session when it expires.
- `parse_duration_seconds` reads ISO 8601 durations such as `PT1M6S`, which NX-OS prints in JSON output.
- `parse_duration_seconds` reads uptimes with milliseconds such as `01:07:33:32.000`, which an APIC returns.

### Fixed

- Reports now include the commands a test case recorded before it errored. Previously the output that caused the error was lost.

## 0.8.0 - 2026-12-13

### Breaking Changes

- Huginn now requires Python 3.11 or later. Python 3.10 is no longer supported.

### Added

- Added Netmiko as an alternative SSH backend, selectable per-connection with `ssh_transport: netmiko` (or `auto` which picks Netmiko on Windows and Scrapli elsewhere), so SSH jobs run on Windows where scrapli 2026.10+ has no Windows wheel. The framework still prefers Scrapli on Linux/macOS. Install with `pip install huginn-framework[netmiko]` on non-Windows to use the Netmiko path.
- Set `fail_on_new: true` on a test plan, group or test case to fail supported static checks when new entries appear. By default these jobs report additions without failing, including on devices that had no data during learning.

### Fixed

- Count years in verbose uptime strings so phase comparisons do not falsely report a reset when uptime crosses a year boundary.
- Huginn reconnects lost device sessions and retries interrupted show commands and reads once. A session that fails to close no longer changes the run outcome or prevents results and reports from being written.
- The testbed reference now describes the ACI APIC as `os: apic` and leaf and spine switches as `os: aci`, matching how ACI catalog jobs target them: CLI jobs target `aci` and APIC REST jobs target `apic`.

### Internal

- Dropped xenon in favour of Ruff's built-in cyclomatic complexity checks (C90/mccabe, max-complexity 10). ([#372](https://github.com/ChartinoLabs/Huginn/pull/372))
- Added `RELEASING.md`, which describes how to cut a release.
- Updated the development and docs dependencies (ruff 0.17.6, ty 0.0.107, pre-commit 4.7.0, pytest-asyncio 1.5.0, mdformat 1.0.0 with mdformat-gfm in place of mdformat-tables, mkdocs-material 9.8.2), the locked runtime dependencies (typer 0.29.2, markdown 3.11.3), the ruff pre-commit hook, and the GitHub Actions (setup-uv v10.4.0, setup-python v7). scrapli stays capped below 2026.10.

## 0.7.0 - 2026-11-18

### Added

- The SSH broker now connects to devices with `os: aci` (ACI leaf and spine switches) using scrapli's `cisco_nxos` platform, so ACI switch jobs can run against switches declared as `os: aci`. ([#357](https://github.com/ChartinoLabs/Huginn/pull/357))

## 0.6.0 - 2026-11-17

### Added

- Scope files and scope providers can list per-device `excluded` subfeatures or features. `huginn import` never selects their jobs for that device, even when a broader feature or category name matches, and reports each excluded job. ([#333](https://github.com/ChartinoLabs/Huginn/pull/333))
- Scope providers can now take a single `ScopeRequest` argument, which gives them the test plan path, the loaded catalog and its taxonomy as well as the project root and testbed. Providers that take `(project_root, testbed)` keep working. ([#335](https://github.com/ChartinoLabs/Huginn/pull/335))
- `huginn.catalog_import.apply_testbed(scope, testbed, target_mode)` is now public, so tools that call the library can check a scope against a testbed and target devices by testbed `os` exactly as `huginn import --testbed` does. ([#337](https://github.com/ChartinoLabs/Huginn/pull/337))
- `load_catalog` now records which taxonomy file it loaded in `Catalog.taxonomy_path` (`None`, with `Catalog.has_taxonomy` false, when there was none). `ImportPlan.taxonomy_path`, the `taxonomy` key of the `huginn import --format json` report, and a line in the text report show the same thing. ([#338](https://github.com/ChartinoLabs/Huginn/pull/338))

### Changed

- `apply_import_plan` now reloads the test plan after writing and raises `ImportVerificationError` (a `CatalogImportError`) if it does not load or lacks an imported test case, group or target. Pass `verify=False` to skip this. The check is also available as `verify_import_plan`, and `huginn import` now relies on it instead of its own reload. ([#339](https://github.com/ChartinoLabs/Huginn/pull/339))

### Fixed

- `huginn execute --commands` now reports a malformed batch file as a single `ERROR:` line with exit code 1 instead of a Python traceback. Each message names the commands file and, for a bad entry, the entry number and field, and a field of the wrong type is reported as the wrong type rather than as missing. ([#329](https://github.com/ChartinoLabs/Huginn/pull/329))
- `huginn import` now accepts the logging options (`--debug`, `--log-level`, `--show-logs`, `--log-file`) and the `[tool.huginn]` `log_file` and `log_level` defaults, like the other commands. ([#330](https://github.com/ChartinoLabs/Huginn/pull/330))
- `huginn import --scope` now accepts a device's `features` written as a mapping of feature names to details, using its keys as the feature names, as well as a list. ([#334](https://github.com/ChartinoLabs/Huginn/pull/334))
- `huginn import --scope-provider` now imports only the provider it names, and exits with the import error when that provider fails to import, instead of importing every installed provider and only warning. ([#336](https://github.com/ChartinoLabs/Huginn/pull/336))
- Huginn no longer leaves an empty `huginn.log` in the working directory: the log file is created only when the first record is written, so usage errors and runs that log nothing no longer create it. ([#340](https://github.com/ChartinoLabs/Huginn/pull/340))
- `huginn prune` no longer leaves an invalid test plan when it empties a test case group: it removes the emptied group, its references in parent groups and phases, and any phases or scenarios left empty. It no longer adds `exclude_tests` entries to composite groups, and it validates the pruned plan before writing, so on failure no file changes. ([#349](https://github.com/ChartinoLabs/Huginn/pull/349))
- `LearningTestCase` now drops the devices that `gather_state` left out of `devices` from `context.targets` before `compare_state`, so jobs no longer have to do it themselves to avoid "missing learned baseline" failures. In testing mode, such a device that the learned parameters contain is reported as `LOST_APPLICABILITY`. ([#351](https://github.com/ChartinoLabs/Huginn/pull/351))
- The SSH and NETCONF brokers no longer offer the default SSH keys in `~/.ssh` when a credential has no `private_key`, which added a full server round trip (about 2 s on IOS-XE) per key to every login. A testbed that relied on default keys without a password must now set `private_key` on the credential or `use_default_keys: true` on the connection. ([#353](https://github.com/ChartinoLabs/Huginn/pull/353))

## 0.5.0 - 2026-10-29

### Added

- `huginn validate` now warns with the code `redundant_test_case` when two or more test cases are copies of each other: they run the same job on the same devices with the same metadata and learned parameters, so they always produce the same result and could be one test case referenced from each phase. Variants created by `huginn reconcile` that expect a different post-change state are not reported. `validate` gains a `--parameters-dir` option to choose where learned parameters are read from. ([#323](https://github.com/ChartinoLabs/Huginn/pull/323))

### Changed

- `huginn run` and `huginn validate` now load each job once, however many test cases in the plan reference it, so plans that point many test cases at the same job plan faster. Test cases that share a job now share its imported module and class, so state kept at module or class level is shared between them. Each test case still runs on its own instance. ([#321](https://github.com/ChartinoLabs/Huginn/pull/321))

### Fixed

- When devices fail to connect at the start of a run, the error now lists every device that failed, not only the first, and names each one with its connection, host and port. A connection that times out is reported as a timeout instead of an authentication failure, and asyncssh errors such as `Connection lost` are reported as connection failures that name the host. ([#315](https://github.com/ChartinoLabs/Huginn/pull/315))
- Connection options nested under an `options:` mapping in a testbed are now flattened into the broker options, and broker connection failures name the device and connection instead of surfacing a bare scrapli error. ([#316](https://github.com/ChartinoLabs/Huginn/pull/316))

## 0.4.1 - 2026-10-25

### Fixed

- Fixed job loading growing memory quadratically with the number of jobs: job-class discovery no longer calls `issubclass()` against the `TestCase` ABC, whose negative cache held about 240 MB for an 800-job test plan. ([#311](https://github.com/ChartinoLabs/Huginn/pull/311))

## 0.4.0 - 2026-10-25

### Added

- Added `huginn import --dry-run`, which selects catalog jobs by the features scoped on each device and reports matches, gaps and the test cases it would create. ([#301](https://github.com/ChartinoLabs/Huginn/pull/301))
- `huginn import` now writes the selected catalog jobs into the test plan, extending existing import groups and widening the targets of test cases it added before. ([#302](https://github.com/ChartinoLabs/Huginn/pull/302))
- Added the `huginn.scope_providers` plugin group and `huginn import --scope-provider`, so an installed package can supply the features found on each device instead of a scope file. ([#303](https://github.com/ChartinoLabs/Huginn/pull/303))
- Added a built-in `junit` reporter that writes `results/<run>/junit.xml` for CI systems such as Jenkins and GitHub Actions, and recorded each test case's `elapsed_seconds` in `run.json` and `result.json`. ([#305](https://github.com/ChartinoLabs/Huginn/pull/305))

### Fixed

- Fresh installs no longer fail at import with `ImportError: cannot import name 'ScrapliAuthenticationFailed' from 'scrapli.exceptions'`, because the `scrapli` dependency is now capped below 2026.10, whose libscrapli rewrite removed the API the SSH and NETCONF brokers use. ([#307](https://github.com/ChartinoLabs/Huginn/pull/307))

### Internal

- Moved the YAML writing used by `huginn inject` into a shared `huginn.plan_writer` module, also used by `huginn import`. ([#302](https://github.com/ChartinoLabs/Huginn/pull/302))

## 0.3.0 - 2026-09-29

### Breaking Changes

- A failed or errored phase now blocks only the phases that depend on it, directly or transitively, instead of every remaining phase in the scenario. Not-applicable and skipped phases no longer block anything, except a phase whose change or action job was skipped in learning mode, which still blocks its dependents.
- Removed the unused test plan `defaults` block. A test plan that sets a top-level `defaults` key now fails to load; set `tags` or `target` on scenarios, phases or test case groups instead.
- Test cases included through nested test case groups now keep each child group's `target` (intersected with the parent's) and `tags` (added to the parent's), so they may run on fewer devices than before, and `--test-case-group` and `--tags` filters now match nested groups.
- `[tool.huginn.plugins]` now rejects unknown keys, non-list `brokers`/`reporters`/`hooks` values and a `config` table whose values are not tables, instead of silently accepting them.
- `huginn run` and `huginn relearn` now exit non-zero only when a test case is `failed`, `errored`, `lost_applicability` or `blocked`. A run whose results are only `passed`, `not_applicable` or `skipped` now exits 0 (it previously exited 1 for any run that was not fully `passed`), and test cases blocked only because learning mode skipped a change job do not fail the run.

### Added

- Added `huginn relearn` command to selectively re-learn parameters for failed tests from the latest testing run. ([#153](https://github.com/ChartinoLabs/Huginn/pull/153))
- Added optional `description`, `priority`, `category`, `is_automated`, and `metadata` fields to `TestCaseDefinition` for richer test case declarations and external tooling integration. ([#197](https://github.com/ChartinoLabs/Huginn/pull/197))
- Added `load_test_case_parameters()` and `list_available_parameters()` synchronous helpers to `huginn.parameters` for reading learned parameters without the async execution engine.
- Added `resolve_job_file_path()`, `read_job_source()`, and `extract_test_case_metadata()` to `huginn.jobs` for inspecting job files and class metadata without executing tests.
- Added a CLI reference page documenting every `huginn` command, option, environment variable and exit code.
- Added documentation for the `huginn relearn` command: concepts page and CLI reference.
- Added public `resolve_targets()` and `TargetResolutionError` to `huginn.runner` for resolving test case target devices without executing tests.
- Added the `LOST_APPLICABILITY` result status: in testing mode, a device that supported a job's command when parameters were learned but no longer does now fails the test (and the run) instead of passing as `NOT_APPLICABLE`, with its own count in the run summary, `run.json` and the HTML report. `LearningTestCase.learned_devices()` can be overridden for parameter schemas without a `devices` mapping.
- Huginn now supports Python 3.10; the minimum supported version is lowered from 3.11.
- Jobs now receive the test plan's external data model as `context.data_model`: Huginn deep-merges the YAML files under `data_model.path` (or `--data-model` / `HUGINN_DATA_MODEL`) once per run for `run`, `validate` and `relearn`, and exposes it read-only.
- Scenarios, phases and test case groups now load their optional `description`, which appears in `run.json` and under each heading in the HTML report.
- Test plan and testbed files now produce a warning for each key Huginn does not read, with the file, the dotted key path and a "did you mean" suggestion; turn them off with `--no-unknown-key-warnings`, `HUGINN_NO_UNKNOWN_KEY_WARNINGS` or `[tool.huginn] unknown_key_warnings = false`. The testbed top-level `name` is now a validated string stored as `Testbed.name`.
- Testbed device `metadata` is now loaded and exposed to jobs as a read-only `Device.metadata` mapping.
- Testbed files now expand `${VAR}` and `${VAR:-default}` environment variable references in string values at load time, and fail with an error naming the variable when one is not set.
- The CLI now reads project defaults for `test_plan`, `testbed`, `inventory_plugin`, `parameters_dir`, `results_dir`, `output_dir`, `log_file` and `log_level` from `[tool.huginn]` in `pyproject.toml`, below CLI flags and `HUGINN_*` environment variables.
- `huginn run` and `huginn relearn` now call installed hook plugins (the `huginn.hooks` entry point group, filtered by `[tool.huginn.plugins] hooks`) at every lifecycle event, from `run_start` to `run_end`, including `on_failure` and `on_error`. A hook can skip a phase, group or test case by returning `HookSignal.SKIP` or `HookSkip("reason")`, which records its test cases as `skipped` with skip kind `hook` and does not block dependent phases. A hook that raises prints a warning and the run continues. See the new Hook Plugins reference page. A hook can also stop the whole run by returning `HookAbort("reason")` from any event except `run_end`: running test cases finish, every test case that has not started is recorded `blocked` with block kind `hook_abort`, `run.json` records the abort in a new `aborted` field, and the run exits 1. An abort on `run_start` connects no device. The Hook Plugins page adds tested example plugins for webhook notifications, a testbed lock and job telemetry.

### Changed

- Reconciled test case and group IDs now include the scenario name as a suffix for disambiguation across scenarios. ([#163](https://github.com/ChartinoLabs/Huginn/pull/163))
- Raise the minimum supported `typer` version from 0.9.0 to 0.16.0, the oldest release that handles the CLI's `X | None` option annotations on Python 3.10 and supports Click 8.2.

### Fixed

- Fixed `huginn reconcile` not carrying over `exclude_devices` target constraints from parent test case definitions. ([#154](https://github.com/ChartinoLabs/Huginn/pull/154))
- An invalid `--test-id-pattern` regular expression is now a usage error (exit code 2) instead of a traceback, and `inject --id-style` rejects styles other than `prefix-counter`.
- Corrected the execution modes, relearn and prune docs to describe the parameters directory, the per-run mode, current sample output and exit codes.
- Corrected the installation docs and README to state the Python 3.10 minimum, the real `huginn version` output and the full runtime dependency list, and updated the project status on the docs landing page.
- Corrected the package jobs reference with installable dependency pins, the actual job reference resolution and validation behavior, and module path import requirements.
- Corrected the quick start guide to include the Muninn install step, match the real HTML report layout, and describe test failure messages accurately.
- Corrected the reconcile docs to use the real `<id>-<scenario>-<phase>` naming, select reconciled variants by test ID when re-learning, and document side effects, logging options, and exit codes.
- Corrected the test plan reference to document the scenarios hierarchy and fixed its Complete Example.
- Corrected the testbed reference so its REST examples load, and documented the supported protocols, connection options, credential fields, OS identifiers, and where each testbed check is enforced.
- Corrected the volatile validation guide on broker caching, the per-device operator schema and how to change operators, and documented the supported operators, custom-scheme hooks, and the silent pass when nothing is observed.
- Fixed `huginn version` crashing with `PackageNotFoundError`; it now prints the installed Huginn version.
- Fixed the gate and change authoring examples so they run, and corrected the authoring guides on metadata templating, caching, empty-state handling, change-job preconditions and non-CLI actions.
- Fixed the unit testing guide so its example harness runs as written, with fakes that accept the real broker's keywords and a documented pytest layout.
- Job modules that raise while being imported, such as a job file importing a missing dependency, are now reported as a `planning_error` by `huginn validate` and `huginn run` instead of crashing the command.
- Made the glossary the canonical result status table with all seven statuses and the real rollup order, marked LOST_APPLICABILITY as planned, removed the nonexistent Partial status, and corrected the scenario, target, job reference, blocking, and parallelism descriptions on the concepts pages.
- NETCONF connections no longer fail with `TypeError: ... unexpected keyword argument 'platform'`, because the broker stopped passing `platform` to scrapli-netconf's `AsyncNetconfDriver`.
- Plan filters no longer reset a phase's `preserve_cache` or a group's `exclude_tests`, and no longer drop the test plan's `name`, `description` and `data_model`.
- Reconciled test case variants now keep the `target` and `tags` their originals inherited from parent and nested test case groups, so they run on the same devices.
- Rewrote the Context API reference to match the current `Context`, `Device`, `RuntimeBroker`, `CommandResult`, `ResultCollector` and `LearningTestCase` APIs, with runnable examples.
- Rewrote the architecture design page to match the implementation: the scenario hierarchy, the run lifecycle, the real modules and plugin entry points, and an output layout taken from a real run.
- Rewrote the configuration reference to document only the supported `[tool.huginn]` keys, `[tool.huginn.plugins]` schema and `HUGINN_*` environment variables, and updated the CLI, context API, relearn and glossary pages now that the data model is implemented.
- Updated the connection broker, output logging, and future considerations design pages to match the current implementation, including broker entry point discovery, how caching and routing really work, and which job loggers reach huginn.log.
- `huginn prune --remove-orphans` now removes every test case that no group references, including orphans left by an earlier prune and test cases never placed in a group, instead of doing nothing on a follow-up run.
- `huginn relearn` now re-runs each failed test only in the exact scenario and phase where it failed, instead of in every combination of the failed scenarios and phases.
- `parse_duration_seconds` now parses `D:HH:MM:SS`, `D+HH:MM:SS`, and `N days, HH:MM[:SS]` durations instead of returning `0` or dropping the clock.
- `parse_duration_seconds` now parses every component of compact durations such as `1d02h` and `2y3w` instead of silently dropping hours, minutes, seconds, and years.

### Internal

- Switched PyPI publishing to OIDC trusted publishing (no API token required). ([#169](https://github.com/ChartinoLabs/Huginn/pull/169))
- Upgraded ruff to 0.16 and applied its updated formatting, including code blocks in the documentation. ([#206](https://github.com/ChartinoLabs/Huginn/pull/206))
- Reorganized the test suite so each module is named after what its tests cover, moved the hook integration tests into `tests/runner/hooks/`, and renamed the `tests/fixtures/first_slice_runner/` fixtures to `tests/fixtures/runner/`.
- Run the lowest-dependency and per-version CI jobs on their matrix Python instead of the `.python-version` interpreter.
- Run the release workflow's pre-publish tests on Python 3.10 as well, matching the supported versions.

## 0.2.0 - 2026-06-17

### Added

- Added a concepts documentation page for pruning, explaining the motivation, lifecycle placement, and relationship to reconciliation. ([#142](https://github.com/ChartinoLabs/Huginn/pull/142))

### Internal

- Relax mainline dependency version floors to true minimums, pin dev dependencies to exact versions, and add CI job to test lowest dependency bounds. ([#143](https://github.com/ChartinoLabs/Huginn/pull/143))

## 0.1.0 - 2026-06-15

### Added

- Initial release of the `huginn-framework` package with async-first test automation, plugin-based architecture, and SSH/HTTP/NETCONF brokers.
