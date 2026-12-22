"""Runtime broker abstraction for protocol-aware target operations."""

import asyncio
import copy
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, TypeVar, cast

from huginn.brokers import (
    ConnectionBrokerProtocolV1,
    ConnectionConfig,
    ConnectionHandle,
)
from huginn.brokers._connection_loss import is_connection_loss, needs_liveness_check
from huginn.brokers.http import HTTPBroker
from huginn.brokers.netconf import NETCONFBroker
from huginn.brokers.protocol import CommandResult
from huginn.brokers.ssh import SSHBroker
from huginn.enums import BrokerType, ConnectionProtocol
from huginn.models import ConnectionDefinition, CredentialFields, Device
from huginn.plugin_registry import PluginRegistry

_CacheOperation = Literal["execute", "get"]
_CacheKwargs = tuple[tuple[str, str], ...]
_CacheKey = tuple[_CacheOperation, str, str, str, _CacheKwargs]
_Operation = Callable[[ConnectionHandle], Awaitable[CommandResult]]
_TaskResult = TypeVar("_TaskResult")

logger = logging.getLogger(__name__)


def _consume_task_exception(task: asyncio.Task[_TaskResult]) -> None:
    """Retrieve exceptions from detached tasks to avoid unhandled warnings."""
    if not task.cancelled():
        task.exception()


def _copy_command_result(result: CommandResult, *, cached: bool) -> CommandResult:
    """Return an isolated copy of a command result with the requested cache flag."""
    return CommandResult(
        output=result.output,
        structured=copy.deepcopy(result.structured),
        elapsed_ms=result.elapsed_ms,
        cached=cached,
    )


_UNEXPECTED_KWARG = re.compile(r"unexpected keyword argument '([^']+)'")


class RuntimeBrokerError(RuntimeError):
    """Raised when runtime broker operations cannot be completed."""


class RuntimeConnectionError(RuntimeBrokerError):
    """A session was lost or could not be re-established."""


def _is_show_command(command: str) -> bool:
    """Only replay a single show command, never a sequence of commands."""
    words = command.split(maxsplit=1)
    if not words or words[0].lower() != "show":
        return False
    return not any(separator in command for separator in ("\n", "\r", ";", "&&", "||"))


def _rejected_keyword(error: TypeError) -> str | None:
    """Return the keyword a driver rejected, or None for any other TypeError."""
    match = _UNEXPECTED_KWARG.search(str(error))
    return match.group(1) if match else None


@dataclass(frozen=True)
class ConnectFailure:
    """One device-broker pair that failed to connect."""

    device_name: str
    broker_key: str
    message: str


class ConnectTargetsError(RuntimeBrokerError):
    """Raised when one or more device-broker pairs fail to connect.

    Attributes:
        failures: One entry per failed pair. Each message names the device.
    """

    def __init__(self, failures: tuple[ConnectFailure, ...]) -> None:
        """Initialize with one entry per failed device-broker pair."""
        self.failures = failures
        super().__init__(format_connect_failures(failures))


def format_connect_failures(failures: tuple[ConnectFailure, ...]) -> str:
    """Return one message describing every failed device connection."""
    if len(failures) == 1:
        return failures[0].message
    lines = "\n".join(f"  - {failure.message}" for failure in failures)
    return f"{len(failures)} device connections failed:\n{lines}"


def _describe_error(error: BaseException) -> str:
    """Return an error's message, or its type name when the message is empty."""
    return str(error) or type(error).__name__


@dataclass(frozen=True)
class RuntimeBrokerClient:
    """A protocol-pinned broker view for test job access."""

    _runtime_broker: "RuntimeBroker"
    _broker_key: str

    async def execute(
        self,
        target: Device,
        command: str,
        *,
        use_cache: bool = True,
        bust_cache: bool = False,
    ) -> CommandResult:
        """Execute a command using the pinned broker type."""
        return await self._runtime_broker.execute(
            target,
            command,
            broker=self._broker_key,
            use_cache=use_cache,
            bust_cache=bust_cache,
        )

    async def get(
        self,
        target: Device,
        path: str,
        **kwargs: object,
    ) -> CommandResult:
        """Run a GET-style operation using the pinned broker type."""
        return await self._runtime_broker._get_with_pinned_broker(
            target,
            path,
            broker=self._broker_key,
            kwargs=kwargs,
        )

    async def edit(
        self,
        target: Device,
        config: str,
        **kwargs: object,
    ) -> CommandResult:
        """Run an edit-style operation using the pinned broker type."""
        return await self._runtime_broker.edit(
            target,
            config,
            broker=self._broker_key,
            **kwargs,
        )


class RuntimeBroker:
    """Broker facade used by test jobs at runtime."""

    def __init__(
        self,
        *,
        required_brokers: set[BrokerType] | set[str] | None = None,
        registry: PluginRegistry | None = None,
        broker_overrides: dict[str, ConnectionBrokerProtocolV1] | None = None,
        ssh_broker: ConnectionBrokerProtocolV1 | None = None,
        http_broker: ConnectionBrokerProtocolV1 | None = None,
        netconf_broker: ConnectionBrokerProtocolV1 | None = None,
    ) -> None:
        """Initialize runtime broker facade with required broker instances.

        Args:
            required_brokers: Set of broker types needed for this run.
            registry: Plugin registry for discovering broker implementations.
                If None, falls back to direct imports of built-in brokers.
            broker_overrides: Pre-built broker instances keyed by type name.
                Takes precedence over registry discovery.
            ssh_broker: Deprecated. Use broker_overrides instead. Kept for
                backward compatibility with existing tests.
            http_broker: Deprecated. Use broker_overrides instead.
            netconf_broker: Deprecated. Use broker_overrides instead.
        """
        required = required_brokers or {BrokerType.SSH}
        overrides = _merge_legacy_overrides(
            broker_overrides=broker_overrides,
            ssh_broker=ssh_broker,
            http_broker=http_broker,
            netconf_broker=netconf_broker,
        )
        self._brokers: dict[str, ConnectionBrokerProtocolV1] = _build_brokers(
            required_brokers={str(b) for b in required},
            registry=registry,
            overrides=overrides,
        )
        self._handles: dict[tuple[str, str], ConnectionHandle] = {}
        self._dead_sessions: set[tuple[str, str]] = set()
        self._inflight_connections: dict[
            tuple[str, str],
            asyncio.Task[ConnectionHandle],
        ] = {}
        self._operation_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._command_cache: dict[_CacheKey, CommandResult] = {}
        self._inflight_commands: dict[_CacheKey, asyncio.Task[CommandResult]] = {}

    async def connect_targets(
        self,
        targets: list[Device],
        required_brokers: set[BrokerType] | set[str],
    ) -> None:
        """Open required broker connections for all target devices.

        Every device-broker pair is attempted, even when some fail.

        Raises:
            ConnectTargetsError: If any pair fails to connect. It lists every
                failure, each naming the device and broker.
        """
        required_keys = sorted(_normalize_required_broker_strings(required_brokers))
        pairs = [
            (device, broker_key) for device in targets for broker_key in required_keys
        ]
        if not pairs:
            return
        outcomes = await asyncio.gather(
            *(self._connect_target_broker_pair(device, key) for device, key in pairs),
            return_exceptions=True,
        )
        failures: list[ConnectFailure] = []
        first_error: Exception | None = None
        for (device, broker_key), outcome in zip(pairs, outcomes, strict=True):
            if outcome is None:
                continue
            if not isinstance(outcome, Exception):
                raise outcome
            first_error = first_error or outcome
            failures.append(
                ConnectFailure(
                    device_name=device.name,
                    broker_key=broker_key,
                    message=_describe_error(outcome),
                )
            )
        if failures:
            raise ConnectTargetsError(tuple(failures)) from first_error

    async def _connect_target_broker_pair(
        self,
        device: Device,
        broker_key: str,
    ) -> None:
        """Connect one target+broker pair once across concurrent callers."""
        handle_key = (device.name, broker_key)
        if handle_key in self._handles:
            return

        task = self._inflight_connections.get(handle_key)
        if task is None:
            task = self._start_inflight_connection(handle_key, device, broker_key)

        await asyncio.shield(task)

    def _start_inflight_connection(
        self,
        handle_key: tuple[str, str],
        device: Device,
        broker_key: str,
    ) -> asyncio.Task[ConnectionHandle]:
        """Start and register a single-flight connection task."""

        async def _connect() -> ConnectionHandle:
            current = asyncio.current_task()
            try:
                handle = await self._open_connection(device, broker_key)
                if self._inflight_connections.get(handle_key) is current:
                    self._handles.setdefault(handle_key, handle)
                return handle
            finally:
                if self._inflight_connections.get(handle_key) is current:
                    self._inflight_connections.pop(handle_key, None)

        def _on_done(done_task: asyncio.Task[ConnectionHandle]) -> None:
            if self._inflight_connections.get(handle_key) is done_task:
                self._inflight_connections.pop(handle_key, None)
            _consume_task_exception(done_task)

        task = asyncio.create_task(_connect())
        self._inflight_connections[handle_key] = task
        task.add_done_callback(_on_done)
        return task

    async def _open_connection(
        self,
        device: Device,
        broker_key: str,
    ) -> ConnectionHandle:
        """Open and return one runtime connection handle."""
        connection = _select_connection(
            device=device,
            broker_key=broker_key,
        )
        credential = _resolve_credential(device, connection.credential)
        config = ConnectionConfig(
            device_name=device.name,
            host=connection.host,
            port=connection.port,
            os=device.os,
            credentials=credential,
            options=connection.options,
        )
        try:
            return await self._brokers[broker_key].connect(config)
        except TypeError as error:
            rejected = _rejected_keyword(error)
            if rejected is None:
                raise
            raise RuntimeBrokerError(
                f"Device '{device.name}' connection '{connection.name}': "
                f"{broker_key} broker does not accept option '{rejected}'"
            ) from error
        except Exception as error:
            raise RuntimeBrokerError(
                f"Device '{device.name}' connection '{connection.name}' "
                f"({connection.host}:{connection.port}): {_describe_error(error)}"
            ) from error

    async def disconnect_targets(self) -> None:
        """Wait for every session to close, logging failures per device."""
        handles = list(self._handles.items())
        self._handles.clear()
        self._dead_sessions.clear()
        await asyncio.gather(
            *(self._disconnect(key, handle) for key, handle in handles)
        )

    async def _disconnect(self, key: tuple[str, str], handle: ConnectionHandle) -> None:
        device, broker_key = key
        try:
            await self._brokers[broker_key].disconnect(handle)
        except Exception as error:
            logger.warning(
                "Failed to close %s session for %s: %s",
                broker_key,
                device,
                _describe_error(error),
            )

    async def execute(
        self,
        target: Device,
        command: str,
        *,
        broker: BrokerType | str | None = None,
        use_cache: bool = True,
        bust_cache: bool = False,
    ) -> CommandResult:
        """Execute a command for a target device."""
        broker_key = self._resolve_broker_key(target=target, broker=broker)
        cache_key = _build_cache_key(
            operation="execute",
            target=target,
            broker_key=broker_key,
            payload=command,
            kwargs={},
        )
        return await self._run_cached_operation(
            cache_key=cache_key,
            use_cache=use_cache,
            bust_cache=bust_cache,
            lock_key=(target.name, broker_key),
            operation=lambda handle: self._brokers[broker_key].execute(handle, command),
            retry_on_loss=_is_show_command(command),
        )

    async def send_interactive(
        self,
        target: Device,
        interact_events: list[tuple[str, str]] | list[tuple[str, str, bool]],
        *,
        broker: BrokerType | str | None = None,
    ) -> CommandResult:
        """Execute an interactive command sequence on a target device.

        This bypasses the cache since interactive commands are inherently
        stateful and should never be cached.

        Args:
            target: The device to interact with.
            interact_events: List of (input, expected_prompt) or
                (input, expected_prompt, hidden) tuples.
            broker: Optional broker type override.

        Returns:
            The command result.
        """
        broker_key = self._resolve_broker_key(target=target, broker=broker)
        broker_instance = self._brokers[broker_key]
        if not hasattr(broker_instance, "send_interactive"):
            raise RuntimeBrokerError(
                f"Broker '{broker_key}' does not support interactive commands"
            )
        send_interactive = cast(
            Callable[..., Awaitable[CommandResult]], broker_instance.send_interactive
        )
        return await self._run_locked_operation(
            operation=lambda handle: send_interactive(handle, interact_events),
            lock_key=(target.name, broker_key),
        )

    async def get(
        self,
        target: Device,
        path: str,
        *,
        broker: BrokerType | str | None = None,
        use_cache: bool = True,
        bust_cache: bool = False,
        **kwargs: object,
    ) -> CommandResult:
        """Run a GET-style operation for a target device."""
        broker_key = self._resolve_broker_key(target=target, broker=broker)
        cache_key = _build_cache_key(
            operation="get",
            target=target,
            broker_key=broker_key,
            payload=path,
            kwargs=kwargs,
        )
        return await self._run_cached_operation(
            cache_key=cache_key,
            use_cache=use_cache,
            bust_cache=bust_cache,
            lock_key=(target.name, broker_key),
            operation=lambda handle: self._brokers[broker_key].get(
                handle, path, **kwargs
            ),
            retry_on_loss=True,
        )

    async def edit(
        self,
        target: Device,
        config: str,
        *,
        broker: BrokerType | str | None = None,
        **kwargs: object,
    ) -> CommandResult:
        """Run an edit-style operation for a target device."""
        broker_key = self._resolve_broker_key(target=target, broker=broker)
        return await self._run_operation(
            operation=lambda handle: self._brokers[broker_key].edit(
                handle, config, **kwargs
            ),
            lock_key=(target.name, broker_key),
        )

    def clear_cache(self) -> None:
        """Clear all cached command responses for the active run."""
        self._command_cache.clear()
        self._inflight_commands.clear()

    def invalidate_execute_cache(
        self,
        *,
        target: Device,
        command: str,
        broker: BrokerType | str | None = None,
    ) -> None:
        """Invalidate one cached execute response for a target command."""
        broker_key = self._resolve_broker_key(target=target, broker=broker)
        cache_key = _build_cache_key(
            operation="execute",
            target=target,
            broker_key=broker_key,
            payload=command,
            kwargs={},
        )
        self._command_cache.pop(cache_key, None)
        self._inflight_commands.pop(cache_key, None)

    def invalidate_get_cache(
        self,
        *,
        target: Device,
        path: str,
        broker: BrokerType | str | None = None,
        **kwargs: object,
    ) -> None:
        """Invalidate one cached get response for a target/path/kwargs tuple."""
        broker_key = self._resolve_broker_key(target=target, broker=broker)
        cache_key = _build_cache_key(
            operation="get",
            target=target,
            broker_key=broker_key,
            payload=path,
            kwargs=kwargs,
        )
        self._command_cache.pop(cache_key, None)
        self._inflight_commands.pop(cache_key, None)

    def for_protocol(
        self,
        protocol: str | ConnectionProtocol | BrokerType,
    ) -> RuntimeBrokerClient:
        """Return a protocol-pinned broker client for job use."""
        broker_key = normalize_broker_key(protocol)
        if broker_key not in self._brokers:
            raise RuntimeBrokerError(
                f"Broker '{broker_key}' was not planned for this run"
            )
        return RuntimeBrokerClient(_runtime_broker=self, _broker_key=broker_key)

    async def _get_with_pinned_broker(
        self,
        target: Device,
        path: str,
        *,
        broker: str,
        kwargs: dict[str, object],
    ) -> CommandResult:
        """Proxy get() for pinned clients while validating cache controls."""
        normalized_kwargs = dict(kwargs)
        use_cache = self._pop_bool_option(
            normalized_kwargs,
            "use_cache",
            default=True,
        )
        bust_cache = self._pop_bool_option(
            normalized_kwargs,
            "bust_cache",
            default=False,
        )
        return await self.get(
            target,
            path,
            broker=broker,
            use_cache=use_cache,
            bust_cache=bust_cache,
            **normalized_kwargs,
        )

    @staticmethod
    def _pop_bool_option(
        kwargs: dict[str, object],
        key: str,
        *,
        default: bool,
    ) -> bool:
        """Pop and validate boolean option from keyword arguments."""
        raw_value = kwargs.pop(key, default)
        if not isinstance(raw_value, bool):
            raise RuntimeBrokerError(f"'{key}' must be a boolean value")
        return raw_value

    async def _run_cached_operation(
        self,
        *,
        cache_key: _CacheKey,
        use_cache: bool,
        bust_cache: bool,
        lock_key: tuple[str, str],
        operation: _Operation,
        retry_on_loss: bool,
    ) -> CommandResult:
        """Execute an operation with cache and single-flight semantics."""
        if bust_cache:
            self._command_cache.pop(cache_key, None)
            self._inflight_commands.pop(cache_key, None)

        if not use_cache:
            return await self._run_operation(
                operation, lock_key=lock_key, retry_on_loss=retry_on_loss
            )

        cached = self._command_cache.get(cache_key)
        if cached is not None:
            return _copy_command_result(cached, cached=True)

        task = self._inflight_commands.get(cache_key)
        if task is None:
            task = self._start_inflight_command(
                cache_key=cache_key,
                lock_key=lock_key,
                operation=operation,
                retry_on_loss=retry_on_loss,
            )

        result = await asyncio.shield(task)
        return _copy_command_result(result, cached=result.cached)

    def _start_inflight_command(
        self,
        *,
        cache_key: _CacheKey,
        lock_key: tuple[str, str],
        operation: _Operation,
        retry_on_loss: bool,
    ) -> asyncio.Task[CommandResult]:
        """Start and register a single-flight cached command task."""

        async def _execute() -> CommandResult:
            current = asyncio.current_task()
            try:
                result = await self._run_operation(
                    operation, lock_key=lock_key, retry_on_loss=retry_on_loss
                )
                if self._inflight_commands.get(cache_key) is current:
                    self._command_cache[cache_key] = result
                return result
            finally:
                if self._inflight_commands.get(cache_key) is current:
                    self._inflight_commands.pop(cache_key, None)

        def _on_done(done_task: asyncio.Task[CommandResult]) -> None:
            if self._inflight_commands.get(cache_key) is done_task:
                self._inflight_commands.pop(cache_key, None)
            _consume_task_exception(done_task)

        task = asyncio.create_task(_execute())
        self._inflight_commands[cache_key] = task
        task.add_done_callback(_on_done)
        return task

    async def _run_operation(
        self,
        operation: _Operation,
        *,
        lock_key: tuple[str, str],
        retry_on_loss: bool = False,
    ) -> CommandResult:
        """Normalize errors for execute, get and edit as before."""
        try:
            return await self._run_locked_operation(
                operation, lock_key=lock_key, retry_on_loss=retry_on_loss
            )
        except RuntimeBrokerError:
            raise
        except Exception as error:
            raise RuntimeBrokerError(str(error)) from error

    async def _run_locked_operation(
        self,
        operation: _Operation,
        *,
        lock_key: tuple[str, str],
        retry_on_loss: bool = False,
    ) -> CommandResult:
        """Resolve the current handle and recover under the same session lock."""
        lock = self._operation_locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            handle = self._handles.get(lock_key)
            if handle is None:
                raise RuntimeBrokerError(f"Device '{lock_key[0]}' is not connected")
            broker = self._brokers[lock_key[1]]
            if lock_key in self._dead_sessions or not await _is_alive(broker, handle):
                handle = await self._reconnect(lock_key, handle)

            while True:
                try:
                    return await operation(handle)
                except Exception as error:
                    if needs_liveness_check(error, handle):
                        if await _is_alive(broker, handle):
                            raise
                    elif not is_connection_loss(error):
                        raise

                    if not retry_on_loss:
                        self._dead_sessions.add(lock_key)
                        raise RuntimeConnectionError(_describe_error(error)) from error
                    retry_on_loss = False
                    handle = await self._reconnect(lock_key, handle)

    async def _reconnect(
        self, key: tuple[str, str], handle: ConnectionHandle
    ) -> ConnectionHandle:
        """Replace a lost session or leave it marked dead for the next poll."""
        device, broker_key = key
        self._dead_sessions.add(key)
        try:
            replacement = await self._brokers[broker_key].reconnect(handle)
        except Exception as error:
            raise RuntimeConnectionError(
                f"Failed to reconnect {broker_key} session for device '{device}': "
                f"{_describe_error(error)}"
            ) from error
        self._handles[key] = replacement
        self._dead_sessions.discard(key)
        logger.info("Reconnected %s session for device '%s'", broker_key, device)
        return replacement

    def _resolve_broker_key(
        self,
        *,
        target: Device,
        broker: BrokerType | str | None,
    ) -> str:
        """Resolve broker key for an operation call."""
        available: list[str] = [
            broker_key
            for (device_name, broker_key) in self._handles
            if device_name == target.name
        ]
        if not available:
            raise RuntimeBrokerError(f"Device '{target.name}' is not connected")

        if broker is not None:
            requested = broker
            if requested not in available:
                raise RuntimeBrokerError(
                    f"Device '{target.name}' is not connected via '{requested}'"
                )
            return requested

        if len(available) == 1:
            return available[0]

        raise RuntimeBrokerError(
            f"Device '{target.name}' has multiple connected brokers "
            f"{sorted(available)}; "
            "specify broker explicitly"
        )


async def _is_alive(
    broker: ConnectionBrokerProtocolV1, handle: ConnectionHandle
) -> bool:
    """Treat a lost connection during the probe like a negative response."""
    try:
        return await broker.is_alive(handle)
    except Exception as error:
        if is_connection_loss(error):
            return False
        raise RuntimeBrokerError(_describe_error(error)) from error


async def disconnect_runtime_broker(broker: RuntimeBroker) -> None:
    """Keep teardown errors from custom runtime brokers out of run results."""
    try:
        await broker.disconnect_targets()
    except Exception as error:
        logger.warning("Broker teardown failed: %s", _describe_error(error))


def _build_brokers(
    *,
    required_brokers: set[str],
    registry: PluginRegistry | None,
    overrides: dict[str, ConnectionBrokerProtocolV1] | None,
) -> dict[str, ConnectionBrokerProtocolV1]:
    """Instantiate required broker implementations via registry or fallback."""
    if not required_brokers:
        raise RuntimeBrokerError("At least one broker must be required")

    normalized = {normalize_broker_key(b) for b in required_brokers}
    overrides = overrides or {}
    available: dict[str, ConnectionBrokerProtocolV1] = {}

    for broker_name in normalized:
        if broker_name in overrides:
            available[broker_name] = overrides[broker_name]
        elif registry is not None:
            available[broker_name] = registry.resolve_broker(broker_name)
        else:
            available[broker_name] = _fallback_instantiate(broker_name)

    return available


def _fallback_instantiate(broker_name: str) -> ConnectionBrokerProtocolV1:
    """Instantiate a built-in broker by name without the registry.

    Used when no PluginRegistry is provided (backward compat for tests).
    """
    fallback_map: dict[str, type[ConnectionBrokerProtocolV1]] = {
        BrokerType.SSH: SSHBroker,
        BrokerType.HTTP: HTTPBroker,
        BrokerType.NETCONF: NETCONFBroker,
    }
    cls = fallback_map.get(broker_name)
    if cls is None:
        raise RuntimeBrokerError(
            f"No built-in broker for '{broker_name}'. "
            "Provide a PluginRegistry to discover third-party brokers."
        )
    return cls()


def _merge_legacy_overrides(
    *,
    broker_overrides: dict[str, ConnectionBrokerProtocolV1] | None,
    ssh_broker: ConnectionBrokerProtocolV1 | None,
    http_broker: ConnectionBrokerProtocolV1 | None,
    netconf_broker: ConnectionBrokerProtocolV1 | None,
) -> dict[str, ConnectionBrokerProtocolV1] | None:
    """Merge deprecated named broker params into unified overrides dict."""
    merged: dict[str, ConnectionBrokerProtocolV1] = {}
    if broker_overrides:
        merged.update(broker_overrides)
    if ssh_broker is not None:
        merged[BrokerType.SSH] = ssh_broker
    if http_broker is not None:
        merged[BrokerType.HTTP] = http_broker
    if netconf_broker is not None:
        merged[BrokerType.NETCONF] = netconf_broker
    return merged or None


def _normalize_required_broker_strings(
    required_brokers: set[BrokerType] | set[str],
) -> set[str]:
    """Normalize and validate required broker identifiers to strings."""
    if not required_brokers:
        raise RuntimeBrokerError("At least one broker must be required")
    return {normalize_broker_key(broker) for broker in required_brokers}


def _select_connection(
    *,
    device: Device,
    broker_key: str,
) -> ConnectionDefinition:
    """Select connection definition matching the requested broker key."""
    protocol_preferences = _preferred_protocols_for_broker(broker_key)
    for protocol in protocol_preferences:
        for connection in device.connections.values():
            if connection.protocol == protocol:
                return connection
    raise RuntimeBrokerError(
        f"Device '{device.name}' has no connection for broker '{broker_key}'"
    )


def _preferred_protocols_for_broker(
    broker_key: str,
) -> tuple[ConnectionProtocol, ...]:
    """Return preferred connection protocol order for a broker key."""
    if broker_key == BrokerType.SSH:
        return (ConnectionProtocol.SSH,)
    if broker_key == BrokerType.HTTP:
        return (
            ConnectionProtocol.HTTPS,
            ConnectionProtocol.HTTP,
            ConnectionProtocol.REST,
        )
    if broker_key == BrokerType.NETCONF:
        return (ConnectionProtocol.NETCONF,)
    raise RuntimeBrokerError(f"Unsupported broker key '{broker_key}'")


def normalize_broker_key(
    protocol: str | ConnectionProtocol | BrokerType,
) -> str:
    """Normalize protocol/broker aliases into canonical broker keys.

    Built-in protocols are mapped to their canonical BrokerType string.
    Unknown protocols are passed through as-is to support third-party
    broker types discovered via the plugin registry.
    """
    if protocol in {BrokerType.SSH, ConnectionProtocol.SSH, "ssh"}:
        return BrokerType.SSH
    if protocol in {
        BrokerType.HTTP,
        ConnectionProtocol.HTTP,
        ConnectionProtocol.HTTPS,
        ConnectionProtocol.REST,
        "http",
        "https",
        "rest",
    }:
        return BrokerType.HTTP
    if protocol in {BrokerType.NETCONF, ConnectionProtocol.NETCONF, "netconf"}:
        return BrokerType.NETCONF
    return str(protocol)


def _resolve_credential(
    device: Device,
    credential_name: str | None,
) -> CredentialFields:
    """Resolve connection credential by name with default fallback."""
    resolved_name = credential_name or "default"
    if resolved_name not in device.credentials:
        raise RuntimeBrokerError(
            f"Device '{device.name}' is missing credential '{resolved_name}'"
        )
    return device.credentials[resolved_name]


def _build_cache_key(
    *,
    operation: _CacheOperation,
    target: Device,
    broker_key: str,
    payload: str,
    kwargs: dict[str, object],
) -> _CacheKey:
    """Build canonical cache key for an operation call."""
    normalized_kwargs = tuple(
        sorted((key, repr(value)) for key, value in kwargs.items())
    )
    return (operation, target.name, broker_key, payload, normalized_kwargs)
