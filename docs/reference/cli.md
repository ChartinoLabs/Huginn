# CLI Reference

## Overview

The `huginn` command groups every Huginn operation under one entry point. Run `huginn --help`, or `huginn <command> --help`, to print the same options from the installed version.

| Command                         | Purpose                                                                  |
| ------------------------------- | ------------------------------------------------------------------------ |
| [`run`](#run)                   | Execute a test plan against a testbed in learning or testing mode.       |
| [`validate`](#validate)         | Validate the testbed and test plan without connecting to devices.        |
| [`execute`](#execute)           | Run ad-hoc commands on testbed devices.                                  |
| [`inject new`](#inject-new)     | Create a new test case group from job files.                             |
| [`inject into`](#inject-into)   | Add job files to an existing test case group.                            |
| [`import`](#import)             | Select catalog jobs that match the features scoped on each device.       |
| [`reconcile`](#reconcile)       | Create post-change variants of test cases that failed in a phase.        |
| [`relearn`](#relearn)           | Re-learn parameters for the tests that failed in the latest testing run. |
| [`prune`](#prune)               | Remove non-applicable tests and devices from the test plan.              |
| [`version`](#version)           | Print the installed Huginn version.                                      |
| [Shell completion](#completion) | Install or print a completion script for the current shell.              |

## Conventions

### Environment variables

Most options can also be set through an environment variable, listed in the Env var column of each table. Options with an empty Env var column can only be set on the command line.

For each option, a value given on the command line takes precedence over its environment variable, which takes precedence over a [project default](configuration.md#project-defaults-in-toolhuginn) in the `[tool.huginn]` table of `./pyproject.toml`, which takes precedence over the built-in default. See [Configuration - Precedence](configuration.md#precedence).

Boolean flags such as `--debug` accept `1`, `true`, `yes` or `on` (and their negative forms) when set through the environment:

```bash
export HUGINN_TESTBED=testbed.yaml
export HUGINN_DEBUG=true
huginn run -m testing -p test_plan/
```

### Repeatable and comma-separated values

Options marked as repeatable can be given more than once, and each value can also hold a comma-separated list. These two commands select the same test cases:

```bash
huginn run -m testing --test-id BGP-SUMMARY-ROUTER-ID --test-id OSPF-NEIGHBOR-STATE
huginn run -m testing --test-id BGP-SUMMARY-ROUTER-ID,OSPF-NEIGHBOR-STATE
```

Whitespace around each item is stripped and duplicates are dropped. When a repeatable option is set through its environment variable, separate the values with spaces or commas, for example `HUGINN_TAGS="ospf,critical"`.

### Default paths

Paths default to locations relative to the current working directory, such as `./test_plan` and `./testbed.yaml`. The Default column in the tables below shows these built-in defaults. A `[tool.huginn]` table in `./pyproject.toml` can replace them for the plan, testbed, parameters, results, output and log file paths, and can set a default inventory plugin; see [Configuration - Supported keys](configuration.md#supported-keys). `huginn <command> --help` marks a default that comes from `pyproject.toml`. When a default path is required and does not exist, the command stops with a usage error.

### Logging options

Every command except `inject`, `version` and shell completion accepts the logging options below, and every command that prints output (including `inject new` and `inject into`) accepts `--no-color` and `--legacy-output`. They are listed here once and referred to as the logging options in the tables below.

| Option            | Short | Env var                | Default        | Description                                                                           |
| ----------------- | ----- | ---------------------- | -------------- | ------------------------------------------------------------------------------------- |
| `--debug`         |       | `HUGINN_DEBUG`         | off            | Enable DEBUG-level logging. Overrides `--log-level`.                                  |
| `--log-level`     |       | `HUGINN_LOG_LEVEL`     | `INFO`         | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`).                                  |
| `--show-logs`     |       | `HUGINN_SHOW_LOGS`     | off            | Stream logs to the console in addition to the log file (split panel in a TTY).        |
| `--log-file`      |       | `HUGINN_LOG_FILE`      | `./huginn.log` | Path to the log file. Created on the first log record.                                |
| `--no-color`      |       | `HUGINN_NO_COLOR`      | off            | Disable colored console output even in a TTY. Also respects the `NO_COLOR` env var.   |
| `--legacy-output` |       | `HUGINN_LEGACY_OUTPUT` | off            | Use the legacy flat timestamped console output style instead of progress bars/tables. |

### Unknown key warnings

Every command that loads a test plan or testbed warns about keys that Huginn does not read, such as `depend_on` instead of `depends_on`. Each warning names the file, the dotted key path and, when one is close, the recognized key you probably meant. Warnings never change the exit code. See [Test Plan Specification - Unknown keys](test-plan.md#unknown-keys) and [Testbed Specification - Unknown keys](testbed.md#unknown-keys).

To turn them off, pass `--no-unknown-key-warnings`, set `HUGINN_NO_UNKNOWN_KEY_WARNINGS=true`, or set `unknown_key_warnings = false` in `[tool.huginn]` (see [Configuration - Supported keys](configuration.md#supported-keys)). The option is available on `run`, `validate`, `execute`, `inject new`, `inject into`, `reconcile`, `relearn` and `prune`.

### Usage errors

A missing required option, an invalid value, or a conflicting combination of options is reported as a usage error with exit code 2 before any work starts. This applies to every command, so the exit code tables below list code 2 only where a command also uses it for other failures.

## run

Execute a test plan against infrastructure. In learning mode, current device state is captured as baseline parameters. In testing mode, current state is compared against the learned parameters.

```
huginn run --mode <learning|testing> [--plan <path>] [--testbed <path> | --inventory-plugin <name>]
           [--tags <tags>] [--exclude-tags <tags>] [--scenario <ids>] [--phase <ids>]
           [--test-case-group <ids>] [--test-id <ids>] [--test-id-pattern <regex>]
           [--results-dir <path>] [--parameters-dir <path>] [--output-dir <path>]
           [--verbose] [--no-unknown-key-warnings] [logging options]
```

| Option                      | Short | Env var                          | Default                | Description                                                                                                                        |
| --------------------------- | ----- | -------------------------------- | ---------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `--mode`                    | `-m`  | `HUGINN_MODE`                    | (required)             | Execution mode. One of `learning` or `testing`.                                                                                    |
| `--plan`                    | `-p`  | `HUGINN_PLAN`                    | `./test_plan`          | Path to test plan YAML file or directory of YAML files.                                                                            |
| `--testbed`                 | `-t`  | `HUGINN_TESTBED`                 | `./testbed.yaml`       | Path to testbed YAML file defining device inventory. Mutually exclusive with `--inventory-plugin`.                                 |
| `--inventory-plugin`        | `-i`  | `HUGINN_INVENTORY_PLUGIN`        | none                   | Use an inventory plugin instead of a static testbed YAML file. Mutually exclusive with `--testbed`.                                |
| `--tags`                    |       | `HUGINN_TAGS`                    | none                   | Run only test cases that have every listed tag. Repeatable, comma-separated.                                                       |
| `--exclude-tags`            |       | `HUGINN_EXCLUDE_TAGS`            | none                   | Skip test cases that have any listed tag. Repeatable, comma-separated.                                                             |
| `--scenario`                |       | `HUGINN_SCENARIO`                | none                   | Run only the listed scenarios. Repeatable, comma-separated.                                                                        |
| `--phase`                   |       | `HUGINN_PHASE`                   | none                   | Run only the listed phases. Requires `--scenario`. Repeatable, comma-separated.                                                    |
| `--test-case-group`         |       | `HUGINN_TEST_CASE_GROUP`         | none                   | Run only the listed test case groups. Repeatable, comma-separated.                                                                 |
| `--test-id`                 |       | `HUGINN_TEST_ID`                 | none                   | Run only the listed test case IDs. Repeatable, comma-separated.                                                                    |
| `--test-id-pattern`         |       | `HUGINN_TEST_ID_PATTERN`         | none                   | Python regular expression matched anywhere in the test case ID, for example `'-post-shutdown$'`.                                   |
| `--data-model`              | `-d`  | `HUGINN_DATA_MODEL`              | none                   | Data model directory. Overrides the test plan's `data_model.path`. A relative path resolves against the current working directory. |
| `--results-dir`             |       | `HUGINN_RESULTS_DIR`             | `./results/`           | Directory where run results are written.                                                                                           |
| `--parameters-dir`          |       | `HUGINN_PARAMETERS_DIR`          | `./parameters/`        | Directory where learned parameters are written in learning mode and read in testing mode.                                          |
| `--output-dir`              |       | `HUGINN_OUTPUT_DIR`              | `<run-dir>/artifacts/` | Directory for run artifacts.                                                                                                       |
| `--verbose`                 |       | `HUGINN_VERBOSE`                 | off                    | Print a status line for every test case, including passing tests.                                                                  |
| `--no-unknown-key-warnings` |       | `HUGINN_NO_UNKNOWN_KEY_WARNINGS` | off                    | Do not warn about unknown keys in the test plan or testbed. See [Unknown key warnings](#unknown-key-warnings).                     |
| logging options             |       |                                  |                        | See [Logging options](#logging-options).                                                                                           |

### Filtering

Filters narrow the test plan before it is validated and executed. All filters combine, so a test case must pass every filter that is given. `--scenario`, `--phase`, `--test-case-group` and `--test-id` match any listed value, `--tags` requires every listed tag, and `--exclude-tags` drops a test case that has any listed tag.

`--phase` is rejected with `--phase requires --scenario to be specified.` unless `--scenario` is also given, because phase names are scoped to a scenario.

```bash
huginn run -m testing -t testbed.yaml -p test_plan/ --scenario ospf-area-change --phase post-change
huginn run -m testing -t testbed.yaml -p test_plan/ --tags ospf,critical --exclude-tags slow
huginn run -m learning -t testbed.yaml -p test_plan/ --test-id-pattern '-post-shutdown$'
```

See [Test Plan Specification - CLI Filtering](test-plan.md#cli-filtering) for how filters interact with groups and phases. A filter that matches nothing is not an error: the run completes with `No test cases were selected for execution` and exits 0.

### Exit codes

| Code | Meaning                                                                                                                                                                           |
| ---- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 0    | No test case is `failed`, `errored`, `lost_applicability` or `blocked`. This includes a run whose test cases are all `not_applicable` or `skipped`, and a run with no test cases. |
| 1    | At least one test case is `failed`, `errored`, `lost_applicability` or `blocked`; the testbed or test plan could not be loaded; or a broker error occurred.                       |
| 2    | Usage error; inventory plugin failure; phase dependencies in a scenario could not be resolved; or results or reports could not be written.                                        |

A test case that is `blocked` only because a phase it depends on was not run in learning mode does not count toward exit code 1. In learning mode, change and action jobs are skipped, and the phases after them are blocked (see [Blocking in learning mode](test-plan.md#blocking-in-learning-mode)). That is the expected outcome of learning a change-validation plan, so a learning run where only this happens exits 0. The run summary still counts these test cases as `blocked`, and the command prints how many of them were blocked this way. A test case blocked by a failed, errored or lost-applicability phase still makes the run exit 1.

After the run, the command renders a phase summary table (always showing `Pass` and `Fail`, and adding `Err`, `Lost`, `Block`, `Skip` and `N/A` when non-zero), a callout for failures and collapsed blocked phases, and a final status banner with result and report paths. Pass `--legacy-output` to print the prior flat `Run status:` and `Summary: total=...` lines instead. `lost_applicability` (`Lost`) counts test cases in which a device stopped supporting the job's command after its parameters were learned; see [Lost Applicability](../concepts/glossary.md#lost-applicability).

An invalid `--test-id-pattern` regular expression is a [usage error](#usage-errors): the run does not start and the command exits 2.

## validate

Validate the testbed and test plan without executing tests. Validation loads both inputs, applies the filters, resolves phase order, and checks that every test case can be loaded and targeted. No devices are contacted.

```
huginn validate --plan <path> [--testbed <path> | --inventory-plugin <name>]
                [--tags <tags>] [--exclude-tags <tags>] [--scenario <ids>] [--phase <ids>]
                [--test-case-group <ids>] [--test-id <ids>] [--test-id-pattern <regex>]
                [--parameters-dir <path>] [--no-unknown-key-warnings] [logging options]
```

| Option                      | Short | Env var                          | Default          | Description                                                                                                                        |
| --------------------------- | ----- | -------------------------------- | ---------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `--plan`                    | `-p`  | `HUGINN_PLAN`                    | (required)       | Path to test plan YAML file or directory of YAML files to validate.                                                                |
| `--testbed`                 | `-t`  | `HUGINN_TESTBED`                 | `./testbed.yaml` | Path to testbed YAML file defining device inventory. Mutually exclusive with `--inventory-plugin`.                                 |
| `--inventory-plugin`        | `-i`  | `HUGINN_INVENTORY_PLUGIN`        | none             | Use an inventory plugin instead of a static testbed YAML file. Mutually exclusive with `--testbed`.                                |
| `--tags`                    |       | `HUGINN_TAGS`                    | none             | Validate only test cases that have every listed tag. Repeatable, comma-separated.                                                  |
| `--exclude-tags`            |       | `HUGINN_EXCLUDE_TAGS`            | none             | Skip test cases that have any listed tag. Repeatable, comma-separated.                                                             |
| `--scenario`                |       | `HUGINN_SCENARIO`                | none             | Validate only the listed scenarios. Repeatable, comma-separated.                                                                   |
| `--phase`                   |       | `HUGINN_PHASE`                   | none             | Validate only the listed phases. Requires `--scenario`. Repeatable, comma-separated.                                               |
| `--test-case-group`         |       | `HUGINN_TEST_CASE_GROUP`         | none             | Validate only the listed test case groups. Repeatable, comma-separated.                                                            |
| `--test-id`                 |       | `HUGINN_TEST_ID`                 | none             | Validate only the listed test case IDs. Repeatable, comma-separated.                                                               |
| `--test-id-pattern`         |       | `HUGINN_TEST_ID_PATTERN`         | none             | Python regular expression matched anywhere in the test case ID.                                                                    |
| `--data-model`              | `-d`  | `HUGINN_DATA_MODEL`              | none             | Data model directory. Overrides the test plan's `data_model.path`. A relative path resolves against the current working directory. |
| `--parameters-dir`          |       | `HUGINN_PARAMETERS_DIR`          | `./parameters/`  | Directory of learned parameters, compared to find test cases that are copies of each other.                                        |
| `--no-unknown-key-warnings` |       | `HUGINN_NO_UNKNOWN_KEY_WARNINGS` | off              | Do not warn about unknown keys in the test plan or testbed. See [Unknown key warnings](#unknown-key-warnings).                     |
| logging options             |       |                                  |                  | See [Logging options](#logging-options).                                                                                           |

The filters behave exactly as they do for [`run`](#filtering), including the rule that `--phase` requires `--scenario`. The validation result is written under `./results/`; `validate` has no `--results-dir` option.

Validation warns with the code `redundant_test_case` when two or more test cases always produce the same result and could be one test case referenced from each phase. It compares their learned parameters in `--parameters-dir`, so a variant created by [`reconcile`](#reconcile) that expects a different post-change state is not reported. See [Test Plan Structure - Reuse a test case or create a new one](../concepts/test-plan-structure.md#reuse-a-test-case-or-create-a-new-one).

```bash
huginn validate -p test_plan/ -t testbed.yaml
huginn validate -p test_plan/ -t testbed.yaml --scenario link-shutdown-r1r2 --phase pre-change
```

### Exit codes

| Code | Meaning                                                                                           |
| ---- | ------------------------------------------------------------------------------------------------- |
| 0    | Validation passed. Warnings, if any, are printed but do not change the exit code.                 |
| 3    | Validation failed, including when the testbed, inventory plugin or test plan could not be loaded. |

An invalid `--test-id-pattern` regular expression is a [usage error](#usage-errors): validation does not start and the command exits 2.

## execute

Run ad-hoc commands on testbed devices and print the raw output. Single-command mode takes `--device` and `--command` together. Batch mode takes `--commands` with a YAML file and cannot be combined with `--device` or `--command`.

```
huginn execute --testbed <path> --device <name> --command <command> [--broker <ssh|http|netconf>] [--no-prompt]
               [--no-unknown-key-warnings] [logging options]
huginn execute --testbed <path> --commands <path> [--no-prompt] [--no-unknown-key-warnings] [logging options]
```

| Option                      | Short | Env var                          | Default    | Description                                                                                                    |
| --------------------------- | ----- | -------------------------------- | ---------- | -------------------------------------------------------------------------------------------------------------- |
| `--testbed`                 | `-t`  | `HUGINN_TESTBED`                 | (required) | Path to testbed YAML file defining device inventory.                                                           |
| `--device`                  |       |                                  | none       | Device name from the testbed. Requires `--command`.                                                            |
| `--command`                 | `-c`  |                                  | none       | Command string or API path to execute on the device. Requires `--device`.                                      |
| `--commands`                |       |                                  | none       | Path to a YAML file defining batch command executions.                                                         |
| `--broker`                  | `-b`  |                                  | `ssh`      | Broker type for single-command mode: `ssh`, `http` or `netconf`.                                               |
| `--no-prompt`               |       |                                  | off        | Hide the simulated device prompt line above command output.                                                    |
| `--no-unknown-key-warnings` |       | `HUGINN_NO_UNKNOWN_KEY_WARNINGS` | off        | Do not warn about unknown keys in the test plan or testbed. See [Unknown key warnings](#unknown-key-warnings). |
| logging options             |       |                                  |            | See [Logging options](#logging-options).                                                                       |

`execute` requires a static testbed file; it does not accept `--inventory-plugin`.

```bash
huginn execute -t testbed.yaml --device spine-01 -c "show version"
huginn execute -t testbed.yaml --device ctrl-01 -c "/api/v1/status" -b http
huginn execute -t testbed.yaml --commands commands.yaml
```

### Batch file format

The `--commands` file is a YAML list. Each entry needs `device` and either `command` or `path` (an alias that reads better for HTTP and NETCONF). `broker` is optional and defaults to `ssh`; `--broker` does not apply in batch mode.

```yaml
- device: spine-01
  command: show version
- device: spine-01
  command: show ip bgp summary
- device: ctrl-01
  path: /api/v1/status
  broker: http
```

### Exit codes

| Code | Meaning                                                                                       |
| ---- | --------------------------------------------------------------------------------------------- |
| 0    | Every command succeeded.                                                                      |
| 1    | At least one command returned an error, or the testbed or batch file could not be loaded.     |
| 2    | Usage error, such as `--device` without `--command` or `--commands` combined with `--device`. |

## inject new

Create a new test case group from job files. `inject new` discovers the job files in `PATH`, adds a test case for each one with an allocated ID, creates a group containing them, and wires the group into the plan through `--phase`, `--parent-group`, or both. At least one of the two is required.

```
huginn inject new <PATH> (--phase <ids> | --parent-group <id>) [--plan <dir>] [--group <id>]
                  [--target-groups <groups>] [--tags <tags>] [--id-style <style>] [--dry-run]
                  [--no-unknown-key-warnings]
```

| Argument | Description                                    |
| -------- | ---------------------------------------------- |
| `PATH`   | Directory of job files or a single `.py` file. |

| Option                      | Short | Env var                          | Default           | Description                                                                                                       |
| --------------------------- | ----- | -------------------------------- | ----------------- | ----------------------------------------------------------------------------------------------------------------- |
| `--phase`                   |       |                                  | none              | Phase(s) to add the new group to, in every scenario that has a phase with that name. Repeatable, comma-separated. |
| `--parent-group`            |       |                                  | none              | Existing composite group to nest the new group under, through its `groups` list.                                  |
| `--plan`                    | `-p`  | `HUGINN_PLAN`                    | `./test_plan`     | Path to the test plan directory. Must be a directory.                                                             |
| `--group`                   |       |                                  | derived from path | Explicit group identifier.                                                                                        |
| `--target-groups`           |       |                                  | none              | Device groups to set as `target.groups` on each new test case. Repeatable, comma-separated.                       |
| `--tags`                    |       |                                  | none              | Tags to set on each new test case. Repeatable, comma-separated.                                                   |
| `--id-style`                |       |                                  | `prefix-counter`  | ID generation style. `prefix-counter` is the only style implemented; any other value is a usage error.            |
| `--dry-run`                 |       |                                  | off               | Print the planned changes without writing any files.                                                              |
| `--no-color`                |       | `HUGINN_NO_COLOR`                | off               | Disable colored console output. See [Logging options](#logging-options).                                          |
| `--legacy-output`           |       | `HUGINN_LEGACY_OUTPUT`           | off               | Use legacy flat timestamped console output. See [Logging options](#logging-options).                              |
| `--no-unknown-key-warnings` |       | `HUGINN_NO_UNKNOWN_KEY_WARNINGS` | off               | Do not warn about unknown keys in the test plan or testbed. See [Unknown key warnings](#unknown-key-warnings).    |

### How IDs and names are derived

Paths are resolved relative to the parent directory of the test plan directory. The ID prefix comes from the job directory path with a leading `jobs/` removed, upper-cased, and with `_` and `/` turned into `-`. For `jobs/iosxe/cdp_global/`, the prefix is `IOSXE-CDP-GLOBAL`, new test cases are numbered `IOSXE-CDP-GLOBAL-1`, `IOSXE-CDP-GLOBAL-2` and so on after the highest existing counter, and the default group ID is `iosxe-cdp-global`.

When `PATH` is a directory, every `.py` file directly inside it is a job, except files whose names start with `_`. Jobs whose path is already referenced by a test case in the plan are skipped.

The command writes test cases to `test_cases/<group>.yaml`, the group to `groups/<group>.yaml`, and phase references to `scenarios.yaml` under the plan directory.

```bash
huginn inject new jobs/iosxe/cdp_global/ --phase pre-change
huginn inject new jobs/iosxe/vrf/ --parent-group state-baseline --target-groups core,edge
huginn inject new jobs/iosxe/bgp/ --parent-group state-baseline --dry-run
```

### Exit codes

| Code | Meaning                                                                                                                                                                                       |
| ---- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 0    | Test cases were injected, the dry run completed, or every job was already in the plan.                                                                                                        |
| 1    | Neither `--phase` nor `--parent-group` was given; the test plan could not be loaded; no job files were found; a job could not be loaded; or the parent group or scenarios file was not found. |

## inject into

Add job files to an existing test case group. `inject into` discovers the job files in `PATH`, adds a test case for each one with an allocated ID, and appends the new IDs to the `tests` list of `GROUP`.

```
huginn inject into <GROUP> <PATH> [--plan <dir>] [--target-groups <groups>] [--tags <tags>] [--id-style <style>] [--dry-run]
                  [--no-unknown-key-warnings]
```

| Argument | Description                                    |
| -------- | ---------------------------------------------- |
| `GROUP`  | Existing group identifier to inject into.      |
| `PATH`   | Directory of job files or a single `.py` file. |

| Option                      | Short | Env var                          | Default          | Description                                                                                                    |
| --------------------------- | ----- | -------------------------------- | ---------------- | -------------------------------------------------------------------------------------------------------------- |
| `--plan`                    | `-p`  | `HUGINN_PLAN`                    | `./test_plan`    | Path to the test plan directory. Must be a directory.                                                          |
| `--target-groups`           |       |                                  | none             | Device groups to set as `target.groups` on each new test case. Repeatable, comma-separated.                    |
| `--tags`                    |       |                                  | none             | Tags to set on each new test case. Repeatable, comma-separated.                                                |
| `--id-style`                |       |                                  | `prefix-counter` | ID generation style. `prefix-counter` is the only style implemented; any other value is a usage error.         |
| `--dry-run`                 |       |                                  | off              | Print the planned changes without writing any files.                                                           |
| `--no-unknown-key-warnings` |       | `HUGINN_NO_UNKNOWN_KEY_WARNINGS` | off              | Do not warn about unknown keys in the test plan or testbed. See [Unknown key warnings](#unknown-key-warnings). |

IDs are derived from `PATH` as described for [`inject new`](#how-ids-and-names-are-derived). The group must be defined in a file under the plan's `groups/` directory.

```bash
huginn inject into cdp-global-baseline jobs/iosxe/cdp_global/
huginn inject into iosxe-vrf-detail jobs/iosxe/vrf_detail/verify_vrf_route_targets.py
```

### Exit codes

| Code | Meaning                                                                                                          |
| ---- | ---------------------------------------------------------------------------------------------------------------- |
| 0    | Test cases were injected, the dry run completed, or every job was already in the plan.                           |
| 1    | The test plan could not be loaded, `GROUP` was not found, no job files were found, or a job could not be loaded. |

## import

Select the jobs in a catalog that match the features found on each device, and add them to the test plan. The command reports each match and each feature no catalog job covers (a gap). With `--dry-run` it reports without changing any files.

```
huginn import --catalog <dir|package> (--scope <file> | --scope-provider <name>[:<config>]) [--taxonomy <file>] [--testbed <file>] [--plan <dir>]
              [--features <names>] [--match-level <level>] [--archetype <names>] [--target <mode>]
              [--group <id>] [--phase <ids>] [--parent-group <id>] [--tags <tags>] [--dry-run]
              [--format <format>] [--no-unknown-key-warnings] [logging options]
```

| Option                      | Short | Env var                          | Default                                 | Description                                                                                                                                                       |
| --------------------------- | ----- | -------------------------------- | --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--catalog`                 |       | `HUGINN_CATALOG`                 | required                                | Catalog directory, or the name of an installed catalog package. The catalog index must be directly inside it.                                                     |
| `--scope`                   |       | `HUGINN_SCOPE`                   | none                                    | Scope file listing the features found on each device. Give exactly one of `--scope` and `--scope-provider`.                                                       |
| `--scope-provider`          |       | `HUGINN_SCOPE_PROVIDER`          | none                                    | Scope provider plugin, as `<name>` or `<name>:<config>`. `file:<path>` is the same as `--scope <path>`. See [Scope providers](catalog-import.md#scope-providers). |
| `--taxonomy`                |       | `HUGINN_CATALOG_TAXONOMY`        | `taxonomy.yaml` beside the index        | Taxonomy file with category, feature and subfeature names, operating system aliases and always-included subfeatures.                                              |
| `--testbed`                 | `-t`  | `HUGINN_TESTBED`                 | `./testbed.yaml` if present             | Testbed to check scoped device names against. Required with `--target devices`. See [Targets and the testbed](catalog-import.md#targets-and-the-testbed).         |
| `--plan`                    | `-p`  | `HUGINN_PLAN`                    | `./test_plan`                           | Path to the test plan directory. Jobs already in the plan are not added again.                                                                                    |
| `--features`                |       |                                  | all                                     | Only consider these scoped features. Repeatable, comma-separated.                                                                                                 |
| `--match-level`             |       |                                  | `feature`                               | Broadest catalog field a feature may match: `subfeature`, `feature` or `category`.                                                                                |
| `--archetype`               |       |                                  | `static-validation,volatile-validation` | Job archetypes to select. `change` and `gate` jobs are only selected when listed. Repeatable, comma-separated.                                                    |
| `--target`                  |       |                                  | `os`                                    | Target new test cases by operating system (`target.os`) or only at the devices that run the feature (`target.devices`).                                           |
| `--group`                   |       |                                  | `catalog-import`                        | Composite group that holds one child group per subfeature.                                                                                                        |
| `--phase`                   |       |                                  | none                                    | Phase(s) to add the import group to, in every scenario that has a phase with that name. Repeatable, comma-separated.                                              |
| `--parent-group`            |       |                                  | none                                    | Existing composite group to nest the import group under, through its `groups` list.                                                                               |
| `--tags`                    |       |                                  | none                                    | Tags to add to each new test case, after `catalog` and the subfeature. Repeatable, comma-separated.                                                               |
| `--dry-run`                 |       |                                  | off                                     | Print the matches, gaps and planned changes without writing any files.                                                                                            |
| `--format`                  |       |                                  | `text`                                  | Report format: `text`, or `json` for the full plan as one JSON object on stdout.                                                                                  |
| `--no-unknown-key-warnings` |       | `HUGINN_NO_UNKNOWN_KEY_WARNINGS` | off                                     | Do not warn about unknown keys in the test plan or testbed. See [Unknown key warnings](#unknown-key-warnings).                                                    |
| logging options             |       |                                  |                                         | See [Logging options](#logging-options).                                                                                                                          |

The plan must be a directory. New test cases go to `test_cases/<group>.yaml`, and the import group and its child groups to `groups/<group>.yaml`. The parent group and the scenarios file are updated in place. The parent group and scenarios file are checked before anything is written, and the plan is loaded again afterwards to confirm it is still valid.

See [Catalog Import](catalog-import.md) for the catalog index, taxonomy and scope formats, how features are matched, and how existing test cases are updated.

```bash
huginn import --catalog ./catalog --scope scope.yaml --dry-run
huginn import --catalog ./catalog --scope scope.yaml --phase pre-change
huginn import --catalog my_catalog --scope scope.yaml --parent-group state-baseline --match-level category
huginn import --catalog ./catalog --scope scope.yaml --target devices --testbed testbed.yaml --format json
huginn import --catalog ./catalog --scope-provider my-provider:lab --dry-run
```

### Exit codes

| Code | Meaning                                                                                                                                                                                                                                                                                                                        |
| ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 0    | The import was written, the dry run completed, or the test plan already holds every selected job. Gaps do not change the exit code.                                                                                                                                                                                            |
| 1    | The catalog, its index, the taxonomy, the scope file, the testbed or the test plan could not be read; the plan is not a directory; the parent group or scenarios file was not found; `--target devices` was given without a testbed or with scoped devices the testbed does not define; or the updated plan failed validation. |
| 2    | Usage error, such as a missing required option or an invalid `--match-level`, `--target` or `--format` value.                                                                                                                                                                                                                  |

## reconcile

Create post-change variants of the test cases that failed in a phase of the latest testing run.

```
huginn reconcile --plan <path> --phase <phase-name> [--scenario <scenario-id>] [--results-dir <path>] [--parameters-dir <path>]
                 [--no-unknown-key-warnings] [logging options]
```

`--plan`/`-p` and `--phase` are required. `--plan` reads `HUGINN_PLAN`, `--phase` reads `HUGINN_PHASE`, `--scenario` reads `HUGINN_SCENARIO`, `--results-dir` reads `HUGINN_RESULTS_DIR`, `--parameters-dir` reads `HUGINN_PARAMETERS_DIR`, and `--no-unknown-key-warnings` reads `HUGINN_NO_UNKNOWN_KEY_WARNINGS` (see [Unknown key warnings](#unknown-key-warnings)). Unlike `run`, `--phase` and `--scenario` take a single value each. The command exits 0 on success or when there is nothing to reconcile, and 1 when reconciliation cannot proceed.

See [Parameter Reconciliation](reconcile.md) for the full option table, exit codes and workflow.

## relearn

Re-learn parameters for the tests that failed, errored or lost applicability in the latest testing run, in the exact scenario and phase where each one failed.

```
huginn relearn [--plan <path>] [--testbed <path> | --inventory-plugin <name>] [--scenario <id>] [--phase <id>]
               [--results-dir <path>] [--parameters-dir <path>] [--output-dir <path>]
               [--no-unknown-key-warnings] [logging options]
```

The options match those of `run` with the same names and environment variables, including `--no-unknown-key-warnings` and the `./test_plan` and `./testbed.yaml` defaults. `--scenario` and `--phase` take a single value each and filter the failures to re-learn; `--phase` does not require `--scenario`. `--data-model`/`-d` overrides the test plan's `data_model.path`, as for `run`. The command exits 0 when there are no failures to re-learn or when no re-learned test case is `failed`, `errored` or `blocked`, 1 when one is, and 2 in the same run-level error cases as `run`. As for `run`, `not_applicable` and `skipped` results, and test cases blocked only because a phase was not run in learning mode, do not cause a non-zero exit.

See [Selective Re-learning](relearn.md) for the full option table, exit codes and workflow.

## prune

Remove non-applicable tests and device targets from the test plan, based on the latest learning run.

```
huginn prune --plan <path> [--results-dir <path>] [--dry-run] [--remove-orphans] [--no-unknown-key-warnings] [logging options]
```

`--plan`/`-p` is required and reads `HUGINN_PLAN`; `--results-dir` reads `HUGINN_RESULTS_DIR`. `--no-unknown-key-warnings` reads `HUGINN_NO_UNKNOWN_KEY_WARNINGS` (see [Unknown key warnings](#unknown-key-warnings)). `--dry-run` and `--remove-orphans` have no environment variable. The command exits 0 on success or when there is nothing to prune, and 1 when the results or test plan cannot be read or the pruned plan would be invalid, in which case no file is written.

See [Pruning Non-Applicable Tests](prune.md) for the full option table and the changes each option makes.

## version

Print the installed Huginn version and exit 0. `version` takes no options.

```bash
huginn version
```

```
huginn v0.2.0
```

## Completion

The top-level `huginn` command has two options for shell completion. Both detect the current shell.

| Option                 | Short | Env var | Default | Description                                                                 |
| ---------------------- | ----- | ------- | ------- | --------------------------------------------------------------------------- |
| `--install-completion` |       |         | off     | Install completion for the current shell.                                   |
| `--show-completion`    |       |         | off     | Print the completion script for the current shell, to copy or customize it. |

```bash
huginn --install-completion
```

Restart the shell after installing for completion to take effect.
