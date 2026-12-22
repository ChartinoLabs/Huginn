"""Ad-hoc command execution against testbed devices.

This module provides the SDK for executing commands on testbed devices
using Huginn's built-in brokers (SSH, HTTP, NETCONF). It is designed
to be imported directly by consumers such as tac-quicksilver, with a
thin CLI wrapper in ``cli.py``.

Typical SDK usage::

    from huginn.execute import ExecuteCommandSpec, execute_commands
    from huginn.loaders import load_testbed

    testbed = load_testbed(Path("testbed.yaml"))
    specs = [ExecuteCommandSpec(device="spine-01", command="show version")]
    results = await execute_commands(testbed=testbed, specs=specs)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml

from huginn.enums import BrokerType
from huginn.loaders import ConfigurationError
from huginn.models import Testbed
from huginn.output import Output
from huginn.runtime_broker import (
    RuntimeBroker,
    RuntimeBrokerError,
    disconnect_runtime_broker,
    normalize_broker_key,
)
from huginn.utils.commands import is_command_unsupported


@dataclass(frozen=True)
class ExecuteCommandSpec:
    """One command to execute against a testbed device.

    Attributes:
        device: Device name as it appears in the testbed.
        command: CLI command string or API path to execute.
        broker: Broker type to use (``ssh``, ``http``, or ``netconf``).
    """

    device: str
    command: str
    broker: str = "ssh"


@dataclass
class ExecuteCommandResult:
    """Result of executing one command.

    Attributes:
        device: Device name the command was executed against.
        command: The command string that was executed.
        broker: Broker type that was used.
        device_os: OS identifier from the testbed device definition.
        raw_output: Raw text output from the command.
        elapsed_ms: Execution time in milliseconds.
        error: Error message if the command failed, otherwise ``None``.
    """

    device: str
    command: str
    broker: str
    device_os: str | None = None
    raw_output: str | None = None
    elapsed_ms: float | None = None
    error: str | None = None


def load_command_specs(path: Path) -> list[ExecuteCommandSpec]:
    """Load batch command specifications from a YAML file.

    The file must contain a YAML list of mappings. Each mapping requires
    ``device`` and either ``command`` or ``path`` (an alias for HTTP/NETCONF
    ergonomics). The ``broker`` field is optional and defaults to ``ssh``.

    Args:
        path: Path to the YAML file.

    Returns:
        List of command specifications.

    Raises:
        ConfigurationError: If the file cannot be parsed or its structure is
            invalid. The message names the file and, for a bad entry, the
            entry number and field.
    """
    data = _read_command_specs_yaml(path)
    specs = [_parse_one_spec(path, idx, entry) for idx, entry in enumerate(data)]

    if not specs:
        raise ConfigurationError(f"Command specs file {path} contains no entries")

    return specs


def _read_command_specs_yaml(path: Path) -> list[object]:
    """Read and validate the top-level structure of a command specs file."""
    try:
        with open(path) as fh:
            data = yaml.safe_load(fh)
    except (yaml.YAMLError, OSError) as err:
        raise ConfigurationError(
            f"Failed to read command specs from {path}: {err}"
        ) from err

    if not isinstance(data, list):
        raise ConfigurationError(
            f"Command specs file {path} must contain a YAML list, "
            f"got {_type_name(data)}"
        )
    return cast(list[object], data)


def _parse_one_spec(
    path: Path,
    idx: int,
    entry: object,
) -> ExecuteCommandSpec:
    """Parse and validate a single command spec entry."""
    where = f"Command spec #{idx + 1} in {path}"
    if not isinstance(entry, dict):
        raise ConfigurationError(f"{where} must be a mapping, got {_type_name(entry)}")

    fields = cast(dict[str, object], entry)
    device = _require_string(fields, ("device",), where)
    command = _require_string(fields, ("command", "path"), where)

    broker_raw = fields.get("broker", "ssh")
    if not isinstance(broker_raw, str):
        raise ConfigurationError(
            f"{where} has invalid 'broker' field: expected string, "
            f"got {_type_name(broker_raw)}"
        )

    return ExecuteCommandSpec(device=device, command=command, broker=broker_raw)


def _require_string(
    fields: dict[str, object],
    keys: tuple[str, ...],
    where: str,
) -> str:
    """Return the first present field in ``keys``, requiring a non-empty string."""
    label = " or ".join(f"'{key}'" for key in keys)
    key = next((k for k in keys if fields.get(k) not in (None, "")), None)
    if key is None:
        empty = next((k for k in keys if fields.get(k) == ""), None)
        if empty is not None:
            raise ConfigurationError(f"{where} has empty '{empty}' field")
        raise ConfigurationError(f"{where} is missing required {label} field")

    value = fields[key]
    if not isinstance(value, str):
        raise ConfigurationError(
            f"{where} has invalid '{key}' field: expected string, "
            f"got {_type_name(value)}"
        )
    return value


def _type_name(value: object) -> str:
    """Name a parsed YAML value's type for error messages."""
    return "null" if value is None else type(value).__name__


async def execute_commands(
    *,
    testbed: Testbed,
    specs: list[ExecuteCommandSpec],
    output: Output | None = None,
) -> list[ExecuteCommandResult]:
    """Execute command specifications against testbed devices.

    This is the core SDK entry point. It connects to the required devices,
    executes each command using the appropriate broker, and returns results
    with raw output.

    Args:
        testbed: Loaded testbed containing device definitions.
        specs: List of command specifications to execute.
        output: Optional output handler for status messages. Pass ``None``
            for silent operation (SDK callers).

    Returns:
        List of results, one per spec, in the same order.

    Raises:
        ConfigurationError: If a spec references an unknown device or
            an unsupported broker type.
    """
    _validate_specs(testbed, specs)
    if not specs:
        return []
    required_brokers = _compute_required_brokers(specs)
    connection_pairs = _compute_connection_pairs(specs)

    runtime_broker = RuntimeBroker(required_brokers=required_brokers)

    try:
        connected_pairs = await _connect_pairs(
            runtime_broker=runtime_broker,
            testbed=testbed,
            connection_pairs=connection_pairs,
            output=output,
        )
        return await _execute_all(
            runtime_broker=runtime_broker,
            testbed=testbed,
            specs=specs,
            connected_pairs=connected_pairs,
            output=output,
        )
    finally:
        await disconnect_runtime_broker(runtime_broker)


def _validate_specs(
    testbed: Testbed,
    specs: list[ExecuteCommandSpec],
) -> None:
    """Validate that all specs reference known devices and broker types."""
    for spec in specs:
        if spec.device not in testbed.devices:
            available = sorted(testbed.devices.keys())
            bullet_list = "\n".join(f"  - {name}" for name in available)
            raise ConfigurationError(
                f"Device '{spec.device}' not found in testbed. "
                f"Available devices:\n{bullet_list}"
            )
        normalized = normalize_broker_key(spec.broker)
        if normalized not in {
            BrokerType.SSH,
            BrokerType.HTTP,
            BrokerType.NETCONF,
        }:
            raise ConfigurationError(
                f"Invalid broker '{spec.broker}' for device '{spec.device}': "
                f"unsupported broker type. "
                f"Supported: ssh, http, netconf"
            )


def _compute_required_brokers(
    specs: list[ExecuteCommandSpec],
) -> set[BrokerType]:
    """Determine the set of broker types needed across all specs."""
    return {BrokerType(normalize_broker_key(spec.broker)) for spec in specs}


def _compute_connection_pairs(
    specs: list[ExecuteCommandSpec],
) -> list[tuple[str, BrokerType]]:
    """Return unique (device_name, broker_type) pairs in encounter order."""
    seen: set[tuple[str, BrokerType]] = set()
    pairs: list[tuple[str, BrokerType]] = []
    for spec in specs:
        pair = (spec.device, BrokerType(normalize_broker_key(spec.broker)))
        if pair not in seen:
            seen.add(pair)
            pairs.append(pair)
    return pairs


async def _connect_pair(
    *,
    runtime_broker: RuntimeBroker,
    testbed: Testbed,
    device_name: str,
    broker_type: BrokerType,
    output: Output | None,
) -> tuple[str, str] | None:
    """Connect one (device, broker) pair, tolerating per-pair failures."""
    device = testbed.devices[device_name]
    try:
        await runtime_broker.connect_targets([device], {broker_type})
    except RuntimeBrokerError as err:
        if output:
            output.warning(f"Failed to connect: {err}")
        return None
    if output:
        output.status(f"Connected to {device_name} via {broker_type.value}")
    return (device_name, str(broker_type))


async def _connect_pairs(
    *,
    runtime_broker: RuntimeBroker,
    testbed: Testbed,
    connection_pairs: list[tuple[str, BrokerType]],
    output: Output | None,
) -> set[tuple[str, str]]:
    """Connect all unique (device, broker) pairs concurrently."""
    outcomes = await asyncio.gather(
        *(
            _connect_pair(
                runtime_broker=runtime_broker,
                testbed=testbed,
                device_name=device_name,
                broker_type=broker_type,
                output=output,
            )
            for device_name, broker_type in connection_pairs
        )
    )
    return {pair for pair in outcomes if pair is not None}


def _group_specs_by_channel(
    specs: list[ExecuteCommandSpec],
) -> list[list[tuple[int, ExecuteCommandSpec]]]:
    """Group indexed specs by (device, normalized broker) in encounter order."""
    grouped: dict[tuple[str, str], list[tuple[int, ExecuteCommandSpec]]] = {}
    for index, spec in enumerate(specs):
        channel = (spec.device, normalize_broker_key(spec.broker))
        grouped.setdefault(channel, []).append((index, spec))
    return list(grouped.values())


async def _execute_all(
    *,
    runtime_broker: RuntimeBroker,
    testbed: Testbed,
    specs: list[ExecuteCommandSpec],
    connected_pairs: set[tuple[str, str]],
    output: Output | None,
) -> list[ExecuteCommandResult]:
    """Execute channels concurrently while preserving per-channel and output order."""
    results: list[ExecuteCommandResult | None] = [None] * len(specs)
    groups = _group_specs_by_channel(specs)

    async def _run_group(group: list[tuple[int, ExecuteCommandSpec]]) -> None:
        for index, spec in group:
            results[index] = await _execute_one(
                runtime_broker=runtime_broker,
                testbed=testbed,
                spec=spec,
                connected_pairs=connected_pairs,
                output=output,
            )

    await asyncio.gather(*(_run_group(group) for group in groups))
    return [result for result in results if result is not None]


async def _execute_one(
    *,
    runtime_broker: RuntimeBroker,
    testbed: Testbed,
    spec: ExecuteCommandSpec,
    connected_pairs: set[tuple[str, str]],
    output: Output | None,
) -> ExecuteCommandResult:
    """Execute a single command spec and return the result."""
    device = testbed.devices[spec.device]
    broker_key = normalize_broker_key(spec.broker)

    if (spec.device, broker_key) not in connected_pairs:
        return ExecuteCommandResult(
            device=spec.device,
            command=spec.command,
            broker=spec.broker,
            device_os=device.os,
            error=f"Device '{spec.device}' is not connected via '{broker_key}'",
        )

    try:
        if broker_key == BrokerType.SSH:
            cmd_result = await runtime_broker.execute(
                device,
                spec.command,
                broker=broker_key,
                use_cache=False,
            )
        else:
            cmd_result = await runtime_broker.get(
                device,
                spec.command,
                broker=broker_key,
                use_cache=False,
            )

        if output:
            output.status(
                f"Executed on {spec.device} via {spec.broker}: {spec.command} "
                f"({cmd_result.elapsed_ms:.0f}ms)"
            )

        error_msg = None
        if broker_key == BrokerType.SSH and is_command_unsupported(
            cmd_result.output,
        ):
            error_msg = "Device rejected command as invalid or unsupported"
            if output:
                output.warning(f"Command rejected on {spec.device}: {spec.command}")

        return ExecuteCommandResult(
            device=spec.device,
            command=spec.command,
            broker=spec.broker,
            device_os=device.os,
            raw_output=cmd_result.output,
            elapsed_ms=cmd_result.elapsed_ms,
            error=error_msg,
        )
    except RuntimeBrokerError as err:
        if output:
            output.warning(f"Command failed on {spec.device}: {spec.command} - {err}")
        return ExecuteCommandResult(
            device=spec.device,
            command=spec.command,
            broker=spec.broker,
            device_os=device.os,
            error=str(err),
        )
