# Static Parameter Validation Jobs

A static parameter validation job confirms that a previously-learned, deterministic value still matches the current state observed on the testbed. This is the most common archetype in a typical test plan.

## When to use this archetype

Use static parameter validation when the attribute being validated is one of:

- **A fixed value** that does not change unless an explicit configuration or hardware change occurs. Examples: interface descriptions, OSPF costs, BGP ASN configurations, device serial numbers, software versions.
- **An enumerable state value** that transitions between a known set of discrete states. Examples: interface status (`up` / `administratively down`), routing protocol adjacency state (`FULL` / `DOWN`), BGP peering status (`Established` / `Idle`).

Both cases share the property that the *expected* value at any point in the test plan can be captured as a learned parameter and compared exactly.

If the attribute changes continuously as a normal consequence of operation (counters, uptimes, table versions), use [Volatile Parameter Validation](volatile-validation.md) instead.

## Anatomy of a static validation job

A complete reference example follows. The job validates that each BGP neighbor's session state on each device still matches the learned baseline.

```python
"""Atomic BGP neighbor test: session state should match baseline."""

from typing import TypedDict

import muninn

from huginn import CommandSupportResult, Context, LearningTestCase, ResultStatus
from huginn.utils.commands import is_command_unsupported

mn = muninn.Muninn()
mn.load_builtin_parsers()

NOT_SUPPORTED_REASON = "Device does not support '{command}'"
MISSING_LEARNED_BASELINE = (
    "{device} is missing learned BGP neighbor session state baseline parameters"
)
MISSING_CURRENT_STATE = "{device} is missing current BGP neighbor session state"
MISSING_NEIGHBOR = (
    "{device}'s learned BGP neighbor '{neighbor}' is missing from current state."
)
VALUE_MISMATCH = (
    "{device}'s BGP neighbor '{neighbor}' session state has drifted - we expected "
    "'{expected_value}' but found '{current_value}' instead."
)
VALUES_MATCH = (
    "{device}'s current BGP neighbor session state values match baseline parameters"
)


class BgpNeighborStateDeviceParameters(TypedDict):
    values: dict[str, str]


class BgpNeighborStateParameters(TypedDict):
    devices: dict[str, BgpNeighborStateDeviceParameters]


class VerifyBgpNeighborState(LearningTestCase[BgpNeighborStateParameters]):
    """Value check for parsed BGP neighbor session state."""

    supports_fail_on_new = True
    DESCRIPTION = (
        "Validate that each BGP neighbor's session state remains aligned with "
        "the learned baseline."
    )
    SETUP = (
        "- Devices are reachable over SSH.\n"
        "- The `show ip bgp neighbors` command is supported on applicable targets.\n"
        "- Learned BGP neighbor session state baseline parameters are available for testing mode."
    )
    PROCEDURE = (
        "- Execute `show ip bgp neighbors` on each applicable device.\n"
        "- Parse the command output and extract `neighbors.*.bgp_state`.\n"
        "- Compare current values against the learned baseline.\n"
    )
    PASS_FAIL_CRITERIA = (
        "- Pass when each neighbor's session state matches the learned baseline.\n"
        "- Fail on missing baseline/current state, missing neighbors, or value mismatch."
    )

    command = "show ip bgp neighbors"

    async def check_command_support(self, context: Context) -> CommandSupportResult:
        applicable = []
        not_applicable: dict[str, str] = {}
        for device in context.targets:
            result = await context.broker.execute(device, self.command)
            if is_command_unsupported(result.output):
                not_applicable[device.name] = NOT_SUPPORTED_REASON.format(
                    command=self.command,
                )
                continue
            applicable.append(device)
        return CommandSupportResult(
            applicable=applicable, not_applicable=not_applicable
        )

    async def gather_state(self, context: Context) -> BgpNeighborStateParameters:
        devices: dict[str, BgpNeighborStateDeviceParameters] = {}
        for device in context.targets:
            result = await context.broker.execute(device, self.command)
            parsed = mn.parse(os=device.os, command=self.command, output=result.output)
            context.results.add_command_execution(
                device=device.name,
                command=self.command,
                output=result,
                parsed=parsed,
            )
            values: dict[str, str] = {}
            for neighbor, data in parsed["neighbors"].items():
                values[neighbor] = str(data["bgp_state"])
            devices[device.name] = {"values": values}
        return {"devices": devices}

    async def compare_state(
        self,
        *,
        expected: BgpNeighborStateParameters,
        current: BgpNeighborStateParameters,
        context: Context,
    ) -> None:
        for device in context.targets:
            try:
                expected_values = expected["devices"][device.name]["values"]
            except KeyError:
                context.results.add_result(
                    ResultStatus.FAILED,
                    MISSING_LEARNED_BASELINE.format(device=device.name),
                )
                continue

            try:
                current_values = current["devices"][device.name]["values"]
            except KeyError:
                context.results.add_result(
                    ResultStatus.FAILED,
                    MISSING_CURRENT_STATE.format(device=device.name),
                )
                continue

            added = sorted(current_values.keys() - expected_values.keys())
            self.report_new_entries(context, device.name, added)
            has_failures = context.fail_on_new and bool(added)
            for neighbor, expected_value in expected_values.items():
                current_value = current_values.get(neighbor)
                if current_value is None:
                    context.results.add_result(
                        ResultStatus.FAILED,
                        MISSING_NEIGHBOR.format(
                            device=device.name,
                            neighbor=neighbor,
                        ),
                    )
                    has_failures = True
                    continue
                if current_value != expected_value:
                    context.results.add_result(
                        ResultStatus.FAILED,
                        VALUE_MISMATCH.format(
                            device=device.name,
                            neighbor=neighbor,
                            expected_value=expected_value,
                            current_value=current_value,
                        ),
                    )
                    has_failures = True

            if not has_failures:
                context.results.add_result(
                    ResultStatus.PASSED,
                    VALUES_MATCH.format(device=device.name),
                )
```

## What each piece does

### Module-level message constants

Every comparison outcome you might emit gets its own named constant with `{placeholder}` slots. This makes message wording consistent across a job package and easy to grep.

The standard families are:

- `NOT_SUPPORTED_REASON` - applicability skip reason when the show command is unsupported.
- `MISSING_LEARNED_BASELINE` - testing mode failure when the learned parameter file is missing data for a device.
- `MISSING_CURRENT_STATE` - testing mode failure when the current observation is missing data for a device.
- One or more drift messages (`VALUE_MISMATCH`, `MISSING_NEIGHBOR`, …) - per-item failure reasons.
- One pass message (`VALUES_MATCH`) - per-device success.

### TypedDicts

The parameters payload is always wrapped in an outer `<Subject>Parameters` TypedDict containing `devices: dict[str, <Subject>DeviceParameters]`. The inner per-device TypedDict's shape depends on cardinality:

| Inner shape       | When to use                                                                           | Inner field                                                    |
| ----------------- | ------------------------------------------------------------------------------------- | -------------------------------------------------------------- |
| Scalar            | One value per device (e.g. IOS version, hostname, contact email)                      | `value: str`                                                   |
| Single-keyed dict | One value per object per device (e.g. one state per BGP neighbor)                     | `values: dict[str, str]`                                       |
| Double-keyed dict | One value per object-pair per device (e.g. one capability per neighbor per interface) | `<plural>: dict[str, dict[str, str]]`                          |
| Existence dict    | Membership-only checks (e.g. set of expected route prefixes)                          | `<plural>: dict[str, str]` with `"__exists__"` sentinel values |

Always type the parameters in the class generic: `LearningTestCase[<Subject>Parameters]`.

### `check_command_support`

Standard idiom - see [Authoring overview](index.md#command-support). Verify that the show command is supported on each target. Skip targets that respond with an unsupported-command marker.

### `gather_state`

For each target:

1. Execute the show command through the broker.
2. Parse with `mn.parse(os=device.os, command=self.command, output=result.output)`.
3. Record the execution with `context.results.add_command_execution(...)` so the report includes the raw and parsed output.
4. Extract the values you care about into the inner TypedDict shape. When a field is optional in the parser's schema, **omit entries where the value is `None` or empty string** - only include items that have meaningful data. The reference example reads `bgp_state` without a check because the parser always emits it.
5. Stuff the per-device record into `devices[device.name]`.

Return `{"devices": devices}`.

In **learning mode**, the framework persists this return value to a parameter file. In **testing mode**, the framework calls `gather_state` to get the current observation, then loads the persisted file as the expected baseline and calls `compare_state`.

#### Handling empty gathered state

When `gather_state` produces an empty result for a device - an empty `values: {}` dict, an empty `"__exists__"` dict, or an empty scalar `value: ""` - it means the device has no data for the attribute this job validates. In learning mode, saving these empty parameters is misleading: the parameter file exists and looks healthy, but contains nothing to compare against during testing.

The correct behavior is to mark the device as **not applicable** rather than saving empty parameters. The recommended pattern is to check for empty state after extraction, emit a `NOT_APPLICABLE` result for that device, and leave it out of the returned `devices`:

```python
NO_DATA_REASON = "{device}: '{command}' returned no data for this test"


async def gather_state(self, context: Context) -> SomeParameters:
    devices: dict[str, SomeDeviceParameters] = {}
    for device in context.targets:
        result = await context.broker.execute(device, self.command)
        parsed = mn.parse(os=device.os, command=self.command, output=result.output)
        context.results.add_command_execution(
            device=device.name,
            command=self.command,
            output=result,
            parsed=parsed,
        )
        values: dict[str, str] = {}
        for item_key, data in parsed["items"].items():
            value = data.get("target_field")
            if value is not None and str(value) != "":
                values[item_key] = str(value)
        if not values:
            context.results.add_result(
                ResultStatus.NOT_APPLICABLE,
                NO_DATA_REASON.format(device=device.name, command=self.command),
            )
            continue
        devices[device.name] = {"values": values}
    return {"devices": devices}
```

This ensures that:

- Devices with no data are recorded as `NOT_APPLICABLE` in the run results.
- The `devices` mapping only contains devices that have meaningful data.
- `compare_state` does not report the dropped devices as missing a learned baseline. After `gather_state` returns, `LearningTestCase.test()` removes every target absent from `devices` from `context.targets`, so `compare_state` only walks the devices that have data.
- In testing mode, a dropped device that the learned parameters contain had data when they were learned. The framework records it as `LOST_APPLICABILITY`, as it does for a device that lost command support, so the test fails instead of passing silently. See [Lost Applicability](../concepts/glossary.md#lost-applicability).
- Downstream tooling (such as a prune command) can mechanically identify tests with no applicable targets and remove them from the test plan.

The job does not need to change `context.targets` itself. Older jobs that also set `context.targets` to the remaining devices keep working: removing a device that is already gone changes nothing.

Start the `NOT_APPLICABLE` message with the device name, as `NO_DATA_REASON` does. The framework records each omitted device's reason in the run results, which [Pruning Non-Applicable Tests](../reference/prune.md) reads. It takes the reason from the text after the device name, and falls back to the generic "No applicable data for this test" when the message does not start with the device name.

#### Handling devices you can't read

When one device's output can't be parsed, report it without stopping the others: leave it out of `devices` and return it under `errors`, a mapping of device name to message.

```python
except muninn.ParseError as error:
    errors[device.name] = str(error)
    continue
...
return {"devices": devices, "errors": errors}
```

The framework records each one as `ERRORED`, so the run doesn't pass, and still learns or compares every other device. An errored device isn't saved in the learned parameters, isn't `NOT_APPLICABLE`, and isn't passed to `compare_state`. Don't call `add_result(ResultStatus.ERRORED, ...)` for a single device in `gather_state`: an `ERRORED` result there stops the whole test, as it does for an error that isn't tied to one device.

### `compare_state`

For each target, in this order:

1. Try to read `expected["devices"][device.name][...]`. On `KeyError`, emit `MISSING_LEARNED_BASELINE` and `continue` to the next device.
2. Try to read `current["devices"][device.name][...]`. On `KeyError`, emit `MISSING_CURRENT_STATE` and `continue`.
3. Walk the inner items. For each item, classify as missing, mismatched, or matched. Emit per-item `FAILED` results for the first two; track a `has_failures` flag.
4. If `has_failures` is false at the end of the device loop body, emit one `PASSED` result for the device.

For scalar (single-value-per-device) jobs, skip the `has_failures` accumulator - emit `FAILED` or `PASSED` directly.

### Checking new entries

For a static job that compares named entries, declare `supports_fail_on_new = True` on the class. The default is `False`. In `compare_state`, once both mappings are available, call the helper once per device with the names present only in the current data.

```python
added = sorted(current_values.keys() - expected_values.keys())
self.report_new_entries(context, device.name, added)
```

An empty list produces no check. With `context.fail_on_new` enabled, the helper records a failure for each name. Otherwise it records one `INFO` check with the total and up to five names, leaving the test status unchanged. Continue checking learned entries. If your job emits a per-device success message, include strict additions in its failure flag as in the example above.

Keep returning `{"devices": ...}` and omit devices with no data. For jobs that opt in, Huginn saves the names of those checked devices separately under `devices_without_data`. Devices that failed command support are excluded. The framework removes this key before rendering metadata and passing the baseline to `compare_state`. It handles previously empty devices that now have entries and removes them from both `context.targets` and the current device mapping before comparison. Keep your missing-baseline check for unknown devices.

The [plan setting](../reference/test-plan.md#new-entries-in-static-tests) can change between runs. Never store it in learned parameters. Relearn older files to distinguish a checked, empty device from an unknown one.

## Variations by parameter cardinality

The reference example above uses the **single-keyed dict** shape. The other shapes follow the same skeleton with mechanical changes:

### Scalar

```python
class IosVersionDeviceParameters(TypedDict):
    value: str


class IosVersionParameters(TypedDict):
    devices: dict[str, IosVersionDeviceParameters]
```

`compare_state` does a single equality check per device and emits one result.

### Double-keyed dict

```python
class LldpCapabilitiesDeviceParameters(TypedDict):
    capabilities: dict[str, dict[str, str]]  # interface -> neighbor -> value


class LldpCapabilitiesParameters(TypedDict):
    devices: dict[str, LldpCapabilitiesDeviceParameters]
```

`compare_state` walks two nested loops and uses the `has_failures` accumulator.

### Existence dict (membership)

```python
class RouteExistenceDeviceParameters(TypedDict):
    prefixes: dict[str, str]  # prefix -> "__exists__"


class RouteExistenceParameters(TypedDict):
    devices: dict[str, RouteExistenceDeviceParameters]
```

In `gather_state`, store each observed key with the sentinel value `"__exists__"`:

```python
prefixes: dict[str, str] = {}
for prefix in parsed["routes"]:
    prefixes[prefix] = "__exists__"
```

`compare_state` checks dict membership: each learned key must appear in the current observation. The sentinel value is not compared - its purpose is to unambiguously signal that the parameter represents an existence check, not a value check. This avoids confusion with empty values that might result from a parser or job bug.

For double-keyed existence checks (e.g., OSPF neighbor adjacencies keyed by interface and neighbor ID), use nested dicts with `"__exists__"` at the leaf:

```python
class OspfNeighborExistenceDeviceParameters(TypedDict):
    adjacencies: dict[str, dict[str, str]]  # interface -> neighbor_id -> "__exists__"
```

## Common pitfalls

- **Don't pass kwargs to `add_result`.** The convention is positional: `add_result(ResultStatus.FAILED, "message")`.
- **Don't skip `add_command_execution`.** The reporting layer relies on it to render raw and parsed output for debugging.
- **Don't put `command` at module scope.** It belongs as a class attribute (`self.command`). Module-level `command = "..."` makes the show command invisible to subclasses and harder to override per-job.
- **Don't catch `muninn` parser errors silently.** If parsing fails, let the exception propagate or emit `ResultStatus.ERRORED` explicitly with context. Silent failure makes the job look healthy when it isn't.
- **Don't mutate `context.targets`.** The framework owns target filtering: it narrows the targets via `check_command_support`, and after `gather_state` it drops every device left out of `devices`, as described in [Handling empty gathered state](#handling-empty-gathered-state). Treat the targets as read-only. Setting them to the devices that have data, as older jobs do, is harmless.
- **Don't override `setup` or `cleanup`** unless you genuinely need to. The defaults provided by `LearningTestCase` are correct for the vast majority of jobs.

## See also

- [Volatile Parameter Validation](volatile-validation.md) - for attributes that change continuously.
- [Test Plan Specification](../reference/test-plan.md) - how to reference a job from a test case.
- [Glossary](../concepts/glossary.md) - formal definitions of `Job`, `Parameters`, `Test Case`, and related terms.
