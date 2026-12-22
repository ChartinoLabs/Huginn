"""Unit tests for runtime broker protocol selection and dispatch."""

import asyncio
import errno
import gc
import logging
import subprocess
import sys
from dataclasses import dataclass, field
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientConnectionError, ServerDisconnectedError, ServerTimeoutError
from asyncssh import ConnectionLost
from netmiko.exceptions import ReadTimeout, WriteException
from scrapli.exceptions import ScrapliConnectionError

from huginn.brokers import (
    CommandError,
    NotConnectedError,
    OperationError,
    SSHBroker,
    TimeoutError as BrokerTimeoutError,
    _connection_loss,
)
from huginn.brokers.exceptions import ConnectionError as BrokerConnectionError
from huginn.brokers.protocol import (
    CommandResult,
    ConnectionBrokerProtocolV1,
    ConnectionConfig,
    ConnectionHandle,
    ConnectionState,
)
from huginn.enums import BrokerType, ConnectionProtocol
from huginn.models import ConnectionDefinition, Device
from huginn.runtime_broker import (
    ConnectTargetsError,
    RuntimeBroker,
    RuntimeBrokerError,
    RuntimeConnectionError,
)


@dataclass
class _FakeBroker:
    broker_name: str
    connect_calls: int = 0
    disconnect_calls: int = 0
    execute_calls: int = 0
    get_calls: int = 0
    edit_calls: int = 0

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        self.connect_calls += 1
        return ConnectionHandle(
            broker_id=self.broker_name,
            device_name=config.device_name,
            connection_type=self.broker_name,
            state=ConnectionState.CONNECTED,
        )

    async def is_alive(self, handle: ConnectionHandle) -> bool:
        return True

    async def disconnect(self, handle: ConnectionHandle) -> None:
        self.disconnect_calls += 1
        return None

    async def execute(self, handle: ConnectionHandle, command: str) -> CommandResult:
        self.execute_calls += 1
        return CommandResult(output=f"{self.broker_name}:execute:{command}")

    async def get(
        self,
        handle: ConnectionHandle,
        path: str,
        **kwargs: object,
    ) -> CommandResult:
        self.get_calls += 1
        return CommandResult(output=f"{self.broker_name}:get:{path}")

    async def edit(
        self,
        handle: ConnectionHandle,
        config: str,
        **kwargs: object,
    ) -> CommandResult:
        self.edit_calls += 1
        return CommandResult(output=f"{self.broker_name}:edit:{config}")


@pytest.mark.asyncio
async def test_runtime_broker_uses_ssh_for_execute() -> None:
    """Execute dispatches to SSH broker for ssh protocol devices."""
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker("ssh"),
        http_broker=_fake_broker("http"),
        netconf_broker=_fake_broker("netconf"),
    )
    device = _device(protocol="ssh")

    await runtime.connect_targets([device], {BrokerType.SSH})
    result = await runtime.execute(device, "show version")

    assert result.output == "ssh:execute:show version"


@pytest.mark.asyncio
async def test_runtime_broker_maps_https_to_http_broker() -> None:
    """HTTPS protocol is routed to HTTP broker implementation."""
    runtime = RuntimeBroker(
        required_brokers={BrokerType.HTTP},
        ssh_broker=_fake_broker("ssh"),
        http_broker=_fake_broker("http"),
        netconf_broker=_fake_broker("netconf"),
    )
    device = _device(protocol="https")

    await runtime.connect_targets([device], {BrokerType.HTTP})
    result = await runtime.get(device, "/health")

    assert result.output == "http:get:/health"


@pytest.mark.asyncio
async def test_runtime_broker_uses_netconf_for_edit() -> None:
    """NETCONF protocol devices dispatch edit operations to netconf broker."""
    runtime = RuntimeBroker(
        required_brokers={BrokerType.NETCONF},
        ssh_broker=_fake_broker("ssh"),
        http_broker=_fake_broker("http"),
        netconf_broker=_fake_broker("netconf"),
    )
    device = _device(protocol="netconf")

    await runtime.connect_targets([device], {BrokerType.NETCONF})
    result = await runtime.edit(device, "<config/>")

    assert result.output == "netconf:edit:<config/>"


@pytest.mark.asyncio
async def test_runtime_broker_errors_on_missing_default_credential() -> None:
    """Device connection fails when required default credential is absent."""
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker("ssh"),
        http_broker=_fake_broker("http"),
        netconf_broker=_fake_broker("netconf"),
    )
    device = _device(protocol="ssh", credentials={})

    with pytest.raises(RuntimeBrokerError, match="missing credential 'default'"):
        await runtime.connect_targets([device], {BrokerType.SSH})


class _RejectingBroker(_FakeBroker):
    def __init__(self, error: Exception) -> None:
        super().__init__("ssh")
        self._error = error

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        raise self._error


@pytest.mark.asyncio
async def test_runtime_broker_names_connection_for_rejected_option() -> None:
    """An unexpected-keyword TypeError names the device, connection, and key."""
    error = TypeError(
        "AsyncIOSXRDriver.__init__() got an unexpected keyword argument 'options'"
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(_RejectingBroker(error)),
        http_broker=_fake_broker("http"),
        netconf_broker=_fake_broker("netconf"),
    )

    with pytest.raises(RuntimeBrokerError) as excinfo:
        await runtime.connect_targets([_device(protocol="ssh")], {BrokerType.SSH})

    assert (
        "Device 'spine-01' connection 'ssh': ssh broker does not accept option "
        "'options'"
    ) in str(excinfo.value)


@pytest.mark.asyncio
async def test_runtime_broker_prefixes_other_connect_errors() -> None:
    """Other connect failures keep their message with the connection prefixed."""
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(_RejectingBroker(ValueError("boom"))),
        http_broker=_fake_broker("http"),
        netconf_broker=_fake_broker("netconf"),
    )

    with pytest.raises(
        RuntimeBrokerError,
        match=r"Device 'spine-01' connection 'ssh' \(10\.0\.0\.1:22\): boom",
    ):
        await runtime.connect_targets([_device(protocol="ssh")], {BrokerType.SSH})


@pytest.mark.asyncio
async def test_runtime_broker_requires_explicit_broker_when_multiple_connected() -> (
    None
):
    """Operations require broker selection when device has multiple transports."""
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH, BrokerType.NETCONF},
        ssh_broker=_fake_broker("ssh"),
        http_broker=_fake_broker("http"),
        netconf_broker=_fake_broker("netconf"),
    )
    device = _device_with_connections(protocols=["ssh", "netconf"])

    await runtime.connect_targets(
        [device],
        {BrokerType.SSH, BrokerType.NETCONF},
    )

    with pytest.raises(RuntimeBrokerError, match="multiple connected brokers"):
        await runtime.execute(device, "show version")

    result = await runtime.for_protocol("netconf").execute(device, "<rpc/>")
    assert result.output == "netconf:execute:<rpc/>"


@pytest.mark.asyncio
async def test_runtime_broker_reuses_existing_connections() -> None:
    """Repeated connect requests reuse existing target+broker handles."""
    ssh_fake = _FakeBroker("ssh")
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    await runtime.connect_targets([device], {BrokerType.SSH})
    await runtime.connect_targets([device], {BrokerType.SSH})

    assert ssh_fake.connect_calls == 1


@pytest.mark.asyncio
async def test_runtime_broker_caches_execute_by_default() -> None:
    """Repeated execute calls reuse cached output by default."""
    ssh_fake = _FakeBroker("ssh")
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    await runtime.connect_targets([device], {BrokerType.SSH})
    first = await runtime.execute(device, "show version")
    second = await runtime.execute(device, "show version")

    assert first.output == second.output
    assert ssh_fake.execute_calls == 1


@pytest.mark.asyncio
async def test_runtime_broker_execute_can_bypass_cache() -> None:
    """use_cache=False forces backend execution for execute calls."""
    ssh_fake = _FakeBroker("ssh")
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    await runtime.connect_targets([device], {BrokerType.SSH})
    await runtime.execute(device, "show version", use_cache=False)
    await runtime.execute(device, "show version", use_cache=False)

    assert ssh_fake.execute_calls == 2


@pytest.mark.asyncio
async def test_runtime_broker_execute_can_bust_cache() -> None:
    """bust_cache=True refreshes a previously cached execute command."""
    ssh_fake = _FakeBroker("ssh")
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    await runtime.connect_targets([device], {BrokerType.SSH})
    await runtime.execute(device, "show version")
    await runtime.execute(device, "show version", bust_cache=True)

    assert ssh_fake.execute_calls == 2


@pytest.mark.asyncio
async def test_runtime_broker_invalidate_execute_cache() -> None:
    """Explicit execute-cache invalidation forces next command refresh."""
    ssh_fake = _FakeBroker("ssh")
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    await runtime.connect_targets([device], {BrokerType.SSH})
    await runtime.execute(device, "show version")
    runtime.invalidate_execute_cache(target=device, command="show version")
    await runtime.execute(device, "show version")

    assert ssh_fake.execute_calls == 2


@pytest.mark.asyncio
async def test_runtime_broker_deduplicates_concurrent_execute_requests() -> None:
    """Concurrent identical execute calls share one in-flight backend call."""
    ssh_fake = _SlowFakeBroker("ssh")
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    await runtime.connect_targets([device], {BrokerType.SSH})
    await asyncio.gather(
        runtime.execute(device, "show version"),
        runtime.execute(device, "show version"),
    )

    assert ssh_fake.execute_calls == 1


@pytest.mark.asyncio
async def test_runtime_broker_serializes_concurrent_commands_per_channel() -> None:
    """Different concurrent commands on one channel execute one-at-a-time."""
    ssh_fake = _ConcurrencySensitiveFakeBroker("ssh")
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    await runtime.connect_targets([device], {BrokerType.SSH})
    await asyncio.gather(
        runtime.execute(device, "show version", use_cache=False),
        runtime.execute(device, "show inventory", use_cache=False),
    )

    assert ssh_fake.execute_calls == 2
    assert ssh_fake.max_execute_in_flight == 1


@pytest.mark.asyncio
async def test_runtime_broker_caches_get_with_kwargs() -> None:
    """Identical get calls with kwargs reuse cached output."""
    netconf_fake = _FakeBroker("netconf")
    runtime = RuntimeBroker(
        required_brokers={BrokerType.NETCONF},
        netconf_broker=_fake_broker_instance(netconf_fake),
    )
    device = _device(protocol="netconf")

    await runtime.connect_targets([device], {BrokerType.NETCONF})
    await runtime.get(device, "/interfaces", datastore="running")
    await runtime.get(device, "/interfaces", datastore="running")

    assert netconf_fake.get_calls == 1


@pytest.mark.asyncio
async def test_runtime_broker_invalidate_get_cache() -> None:
    """Explicit get-cache invalidation refreshes the next request."""
    netconf_fake = _FakeBroker("netconf")
    runtime = RuntimeBroker(
        required_brokers={BrokerType.NETCONF},
        netconf_broker=_fake_broker_instance(netconf_fake),
    )
    device = _device(protocol="netconf")

    await runtime.connect_targets([device], {BrokerType.NETCONF})
    await runtime.get(device, "/interfaces", datastore="running")
    runtime.invalidate_get_cache(
        target=device,
        path="/interfaces",
        datastore="running",
    )
    await runtime.get(device, "/interfaces", datastore="running")

    assert netconf_fake.get_calls == 2


@pytest.mark.asyncio
async def test_runtime_broker_deduplicates_concurrent_connect_requests() -> None:
    """Concurrent connect calls share one in-flight connect per target+broker."""
    ssh_fake = _SlowFakeBroker("ssh")
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    await asyncio.gather(
        runtime.connect_targets([device], {BrokerType.SSH}),
        runtime.connect_targets([device], {BrokerType.SSH}),
    )

    assert ssh_fake.connect_calls == 1


def _device(
    *,
    protocol: str,
    credentials: dict[str, dict[str, str]] | None = None,
) -> Device:
    """Build a minimal test device with one connection definition."""
    return Device(
        name="spine-01",
        os="nxos",
        credentials=credentials if credentials is not None else _default_credentials(),
        connections={
            protocol: ConnectionDefinition(
                name=protocol,
                protocol=ConnectionProtocol(protocol),
                host="10.0.0.1",
                port=443 if protocol in {"http", "https", "rest"} else 22,
                credential=None,
                options={},
            )
        },
    )


def _device_with_connections(*, protocols: list[str]) -> Device:
    """Build a device with multiple connection definitions."""
    connections = {
        protocol: ConnectionDefinition(
            name=protocol,
            protocol=ConnectionProtocol(protocol),
            host="10.0.0.1",
            port=443 if protocol in {"http", "https", "rest"} else 22,
            credential=None,
            options={},
        )
        for protocol in protocols
    }
    return Device(
        name="spine-01",
        os="nxos",
        credentials=_default_credentials(),
        connections=connections,
    )


def _default_credentials() -> dict[str, dict[str, str]]:
    return {"default": {"username": "admin", "password": "admin"}}


@dataclass
class _SlowFakeBroker(_FakeBroker):
    """Fake broker that yields during connect to force call overlap."""

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        await asyncio.sleep(0.01)
        return await super().connect(config)

    async def execute(self, handle: ConnectionHandle, command: str) -> CommandResult:
        """Yield during execute to force concurrent command overlap."""
        await asyncio.sleep(0.01)
        return await super().execute(handle, command)


@dataclass
class _ConcurrencySensitiveFakeBroker(_FakeBroker):
    """Fake broker that tracks maximum simultaneous execute calls."""

    execute_in_flight: int = 0
    max_execute_in_flight: int = 0

    async def execute(self, handle: ConnectionHandle, command: str) -> CommandResult:
        """Track concurrent execute entry and exit around a small await."""
        self.execute_in_flight += 1
        if self.execute_in_flight > self.max_execute_in_flight:
            self.max_execute_in_flight = self.execute_in_flight

        try:
            await asyncio.sleep(0.01)
            return await super().execute(handle, command)
        finally:
            self.execute_in_flight -= 1


def _fake_broker(name: str) -> ConnectionBrokerProtocolV1:
    return cast(ConnectionBrokerProtocolV1, _FakeBroker(name))


def _fake_broker_instance(broker: _FakeBroker) -> ConnectionBrokerProtocolV1:
    return cast(ConnectionBrokerProtocolV1, broker)


@dataclass
class _UnreachableFakeBroker(_FakeBroker):
    """Fake broker that fails to connect to the named devices."""

    unreachable: frozenset[str] = frozenset()

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        if config.device_name in self.unreachable:
            raise BrokerConnectionError(f"Connection failed to {config.host}: lost")
        return await super().connect(config)


def _named_device(name: str, host: str) -> Device:
    """Build an SSH device with the given name and host."""
    device = _device(protocol="ssh")
    device.name = name
    device.connections["ssh"].host = host
    return device


def _runtime_with_unreachable(*names: str) -> RuntimeBroker:
    """Build a runtime broker whose SSH broker cannot reach the named devices."""
    return RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(
            _UnreachableFakeBroker("ssh", unreachable=frozenset(names))
        ),
        http_broker=_fake_broker("http"),
        netconf_broker=_fake_broker("netconf"),
    )


@pytest.mark.asyncio
async def test_connect_failure_names_device_broker_and_address() -> None:
    """A failed connection names the device, broker, host and port."""
    runtime = _runtime_with_unreachable("r2")

    with pytest.raises(ConnectTargetsError) as exc_info:
        await runtime.connect_targets(
            [_named_device("r2", "192.0.2.10")], {BrokerType.SSH}
        )

    assert str(exc_info.value) == (
        "Device 'r2' connection 'ssh' (192.0.2.10:22): "
        "Connection failed to 192.0.2.10: lost"
    )


@pytest.mark.asyncio
async def test_connect_failures_are_all_reported() -> None:
    """Every failed device is reported, and reachable devices still connect."""
    runtime = _runtime_with_unreachable("r2", "r3")
    reachable = _named_device("r1", "192.0.2.1")
    targets = [
        reachable,
        _named_device("r2", "192.0.2.10"),
        _named_device("r3", "192.0.2.11"),
    ]

    with pytest.raises(ConnectTargetsError) as exc_info:
        await runtime.connect_targets(targets, {BrokerType.SSH})

    assert [(f.device_name, f.broker_key) for f in exc_info.value.failures] == [
        ("r2", "ssh"),
        ("r3", "ssh"),
    ]
    assert str(exc_info.value) == (
        "2 device connections failed:\n"
        "  - Device 'r2' connection 'ssh' (192.0.2.10:22): "
        "Connection failed to 192.0.2.10: lost\n"
        "  - Device 'r3' connection 'ssh' (192.0.2.11:22): "
        "Connection failed to 192.0.2.11: lost"
    )
    result = await runtime.execute(reachable, "show version")
    assert result.output == "ssh:execute:show version"


@pytest.mark.asyncio
async def test_disconnect_waits_for_every_device_and_warns(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken close cannot interrupt another device's slower close."""
    monkeypatch.setattr(logging.getLogger("huginn"), "propagate", True)
    closed = []

    class ClosingBroker(_FakeBroker):
        async def disconnect(self, handle: ConnectionHandle) -> None:
            if handle.device_name == "broken":
                raise BrokenPipeError("channel closed")
            await asyncio.sleep(0.01)
            closed.append(handle.device_name)

    runtime = RuntimeBroker(ssh_broker=_fake_broker_instance(ClosingBroker("ssh")))
    await runtime.connect_targets(
        [_named_device("broken", "10.0.0.1"), _named_device("slow", "10.0.0.2")],
        {"ssh"},
    )

    await runtime.disconnect_targets()

    assert closed == ["slow"]
    assert any(
        record.levelno == logging.WARNING and "broken" in record.getMessage()
        for record in caplog.records
    )


async def _connected_session(
    protocol: str = "ssh",
) -> tuple[RuntimeBroker, Device, MagicMock]:
    """Return a broker that gives each connection a distinct handle."""
    device = _device(protocol=protocol)
    broker = MagicMock(spec=SSHBroker)
    broker.connect.return_value = ConnectionHandle(
        "original", device.name, protocol, ConnectionState.CONNECTED
    )
    broker.is_alive.return_value = True
    broker.reconnect.return_value = ConnectionHandle(
        "replacement", device.name, protocol, ConnectionState.CONNECTED
    )
    runtime = RuntimeBroker(
        required_brokers={protocol}, broker_overrides={protocol: broker}
    )
    await runtime.connect_targets([device], {protocol})
    return runtime, device, broker


@pytest.mark.asyncio
async def test_concurrent_commands_reconnect_once_and_replace_handle(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queued operations and teardown all use the re-established session."""
    monkeypatch.setattr(logging.getLogger("huginn"), "propagate", True)
    caplog.set_level(logging.INFO, logger="huginn")
    runtime, device, broker = await _connected_session()
    original = broker.connect.return_value
    replacement = broker.reconnect.return_value
    broker.is_alive.side_effect = lambda handle: handle is not original

    async def reconnect(handle: ConnectionHandle) -> ConnectionHandle:
        await asyncio.sleep(0)
        return replacement

    broker.reconnect.side_effect = reconnect
    await asyncio.gather(
        runtime.execute(device, "show version"),
        runtime.execute(device, "show clock"),
    )
    await runtime.disconnect_targets()

    broker.reconnect.assert_awaited_once_with(original)
    assert broker.execute.await_count == 2
    assert all(call.args[0] is replacement for call in broker.execute.await_args_list)
    broker.disconnect.assert_awaited_once_with(replacement)
    assert any(
        record.levelno == logging.INFO and device.name in record.getMessage()
        for record in caplog.records
    )


def _ssh_runtime(transport: str) -> tuple[RuntimeBroker, Device]:
    """Use the real SSH broker and select a backend independent of platform."""
    device = _device(protocol="ssh")
    device.connections["ssh"].options["ssh_transport"] = transport
    return RuntimeBroker(ssh_broker=SSHBroker()), device


@pytest.mark.asyncio
async def test_show_retries_scrapli_loss_once() -> None:
    """The real SSH broker wraps transport EOF in a command error."""
    runtime, device = _ssh_runtime("scrapli")
    first, second = MagicMock(), MagicMock()
    for driver in (first, second):
        driver.open = AsyncMock()
        driver.close = AsyncMock()
        driver.isalive.return_value = True
    first.send_command = AsyncMock(side_effect=ScrapliConnectionError("lost"))
    second.send_command = AsyncMock(return_value=MagicMock(result="ok"))
    command = "  SHOW version"
    with patch("huginn.brokers.ssh.AsyncScrapli", side_effect=[first, second]):
        await runtime.connect_targets([device], {"ssh"})
        result = await runtime.execute(device, command)
        cached_result = await runtime.execute(device, command)
        assert cached_result.output == result.output
        assert cached_result.cached is True
        await runtime.disconnect_targets()

    assert result.output == "ok"
    first.send_command.assert_awaited_once_with(command)
    second.send_command.assert_awaited_once_with(command)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("protocol", "cause"),
    [
        ("netconf", ScrapliConnectionError("lost")),
        ("http", ServerDisconnectedError()),
        ("http", ClientConnectionError("closed")),
    ],
)
async def test_get_retries_transport_loss(protocol: str, cause: Exception) -> None:
    """A wrapped connection loss retries the same uncached get with its options."""
    runtime, device, broker = await _connected_session(protocol)
    error = OperationError("read failed")
    error.__cause__ = cause
    broker.get.side_effect = [error, CommandResult("ok")]

    result = await runtime.for_protocol(protocol).get(
        device, "/state", use_cache=False, option=1
    )

    assert result.output == "ok"
    assert broker.get.await_count == 2
    broker.get.assert_awaited_with(broker.reconnect.return_value, "/state", option=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "payload"),
    [
        ("edit", "shutdown"),
        ("send_interactive", [("reload", "confirm")]),
        ("execute", "clear counters"),
        ("execute", "reload"),
        ("execute", "showcase"),
        ("execute", "show version\nreload"),
        ("execute", "show version ; reload"),
    ],
)
async def test_unsafe_operation_waits_for_next_call_to_reconnect(
    method: str, payload: object
) -> None:
    """A lost write is never replayed, even when the old handle looks live."""
    runtime, device, broker = await _connected_session()
    operation = getattr(runtime, method)
    backend = getattr(broker, method)
    backend.side_effect = [BrokenPipeError("lost"), CommandResult("ok")]

    with pytest.raises(RuntimeBrokerError, match="lost"):
        await operation(device, payload)
    backend.assert_awaited_once()
    broker.reconnect.assert_not_awaited()

    await operation(device, payload)
    broker.reconnect.assert_awaited_once()
    backend.assert_awaited_with(broker.reconnect.return_value, payload)


@pytest.mark.asyncio
async def test_second_loss_stops_retry_and_marks_replacement_dead() -> None:
    """A second loss propagates and the following poll gets a new connection."""
    runtime, device, broker = await _connected_session()
    broker.execute.side_effect = [
        NotConnectedError("lost"),
        BrokerConnectionError("lost again"),
        CommandResult("ok"),
    ]

    with pytest.raises(RuntimeBrokerError, match="lost again"):
        await runtime.execute(device, "show version")
    assert broker.execute.await_count == 2
    broker.reconnect.assert_awaited_once()

    result = await runtime.execute(device, "show version")
    assert result.output == "ok"
    assert broker.reconnect.await_count == 2


@pytest.mark.asyncio
async def test_gate_poll_recovers_after_reconnect_failure() -> None:
    """An uncached gate can keep polling while a device comes back online."""
    runtime, device, broker = await _connected_session()
    broker.is_alive.side_effect = [False, True]
    broker.reconnect.side_effect = [
        BrokerConnectionError("still booting"),
        broker.reconnect.return_value,
    ]
    command = "show ip bgp summary"

    with pytest.raises(RuntimeBrokerError, match="spine-01.*still booting"):
        await runtime.execute(device, command, use_cache=False)
    broker.execute.assert_not_awaited()

    await runtime.execute(device, command, use_cache=False)
    assert broker.reconnect.await_count == 2
    broker.execute.assert_awaited_once_with(broker.reconnect.return_value, command)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        CommandError("encountered EOF reading from transport"),
        BrokerTimeoutError("slow"),
        ServerTimeoutError("slow"),
    ],
)
async def test_live_command_error_does_not_reconnect(error: Exception) -> None:
    """Timeouts and command failures on a live channel retain their behavior."""
    runtime, device, broker = await _connected_session()
    broker.execute.side_effect = [error, CommandResult("ok")]

    with pytest.raises(RuntimeBrokerError, match=str(error)):
        await runtime.execute(device, "show version")
    broker.execute.assert_awaited_once()
    await runtime.execute(device, "show version")
    broker.reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_that_closes_the_transport_allows_show_retry() -> None:
    """A timeout can leave a Scrapli transport disconnected."""
    runtime, device, broker = await _connected_session()
    broker.is_alive.side_effect = [True, False]
    broker.execute.side_effect = [BrokerTimeoutError("timeout"), CommandResult("ok")]

    result = await runtime.execute(device, "show version")

    assert result.output == "ok"
    broker.reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_live_interactive_error_keeps_its_type() -> None:
    """Interactive callers can still catch the original command error."""
    runtime, device, broker = await _connected_session()
    broker.send_interactive.side_effect = CommandError("rejected")

    with pytest.raises(CommandError, match="rejected"):
        await runtime.send_interactive(device, [("reload", "confirm")])
    broker.reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_loss_during_liveness_check_reconnects_before_edit() -> None:
    """A probe can itself report a lost transport."""
    runtime, device, broker = await _connected_session()
    broker.is_alive.side_effect = ConnectionResetError("reset")

    await runtime.edit(device, "shutdown")

    broker.edit.assert_awaited_once_with(broker.reconnect.return_value, "shutdown")


@pytest.mark.parametrize(
    "missing", ["scrapli.exceptions", "asyncssh", "netmiko.exceptions"]
)
def test_loss_detection_without_optional_backend(missing: str) -> None:
    """Missing SSH libraries must not break other transport checks."""
    handle = MagicMock(connection_type="ssh", metadata={"backend": "netmiko"})
    with patch.dict(sys.modules, {missing: None}):
        assert _connection_loss.is_connection_loss(ConnectionResetError())
        assert not _connection_loss.is_connection_loss(OSError("Socket is closed"))
        assert _connection_loss.needs_liveness_check(OSError("closed"), handle)


def test_asyncssh_loss_is_detected() -> None:
    """A dropped asyncssh connection counts as a lost connection."""
    assert _connection_loss.is_connection_loss(ConnectionLost("lost"))


def test_import_does_not_load_asyncssh() -> None:
    """Importing asyncssh prints deprecation warnings with recent cryptography."""
    code = "import sys, huginn; sys.exit('asyncssh' in sys.modules)"
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [OSError("Socket is closed"), ReadTimeout("slow"), WriteException("closed")],
)
async def test_netmiko_retries_show_on_confirmed_loss(error: Exception) -> None:
    """A failed write or read on a dead Netmiko channel permits one retry."""
    runtime, device = _ssh_runtime("netmiko")
    first, second = MagicMock(), MagicMock()
    first.remote_conn.closed = False
    first.remote_conn.transport.is_active.side_effect = [True, False]
    first.send_command.side_effect = error
    second.send_command.return_value = "ok"
    with patch("huginn.brokers.ssh.ConnectHandler", side_effect=[first, second]):
        await runtime.connect_targets([device], {"ssh"})
        result = await runtime.execute(device, "show clock")
        await runtime.disconnect_targets()

    assert result.output == "ok"
    first.send_command.assert_called_once_with("show clock")
    second.send_command.assert_called_once_with("show clock")
    first.disconnect.assert_called_once()
    second.disconnect.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [OSError("Socket is closed"), OSError("local I/O"), ReadTimeout("slow")]
)
async def test_live_netmiko_error_does_not_retry(error: Exception) -> None:
    """A live channel keeps its original error and stays usable."""
    runtime, device = _ssh_runtime("netmiko")
    with patch("huginn.brokers.ssh.ConnectHandler") as connect:
        driver = connect.return_value
        driver.remote_conn.closed = False
        driver.remote_conn.transport.is_active.return_value = True
        driver.send_command.side_effect = [error, "ok"]
        await runtime.connect_targets([device], {"ssh"})
        with pytest.raises(RuntimeBrokerError) as exc:
            await runtime.execute(device, "show clock")
        assert not isinstance(exc.value, RuntimeConnectionError)
        assert exc.value.__cause__ is not None
        assert exc.value.__cause__.__cause__ is error
        driver.send_command.assert_called_once_with("show clock")
        assert (await runtime.execute(device, "show clock")).output == "ok"
        connect.assert_called_once()
        await runtime.disconnect_targets()


@pytest.mark.asyncio
async def test_netmiko_lost_edit_reconnects_only_on_next_operation() -> None:
    """A write failure marks the session dead without replaying configuration."""
    runtime, device = _ssh_runtime("netmiko")
    first, second = MagicMock(), MagicMock()
    first.remote_conn.closed = False
    first.remote_conn.transport.is_active.side_effect = [True, False, True]
    first.send_config_set.side_effect = OSError("Socket is closed")
    second.send_command.return_value = "ok"
    with patch(
        "huginn.brokers.ssh.ConnectHandler", side_effect=[first, second]
    ) as connect:
        await runtime.connect_targets([device], {"ssh"})
        with pytest.raises(RuntimeConnectionError):
            await runtime.edit(device, "shutdown")
        connect.assert_called_once()
        assert (await runtime.get(device, "show clock")).output == "ok"
        await runtime.disconnect_targets()

    first.send_config_set.assert_called_once_with(["shutdown"])
    second.send_config_set.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["ssh", "http"])
async def test_plain_oserror_on_other_backends_is_not_loss(protocol: str) -> None:
    """A plain OSError alone cannot authorize replay on another backend."""
    runtime, device, broker = await _connected_session(protocol)
    broker.is_alive.side_effect = [True, False]
    broker.get.side_effect = OSError("Socket is closed")

    with pytest.raises(RuntimeBrokerError) as exc:
        await runtime.get(device, "/state")
    assert not isinstance(exc.value, RuntimeConnectionError)
    broker.get.assert_awaited_once()
    broker.reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_netmiko_unrelated_oserror_does_not_probe_or_retry() -> None:
    """An OS error with a local errno is not Paramiko's closed write."""
    runtime, device = _ssh_runtime("netmiko")
    with patch("huginn.brokers.ssh.ConnectHandler") as connect:
        driver = connect.return_value
        driver.remote_conn.closed = False
        driver.remote_conn.transport.is_active.side_effect = [True, False]
        driver.send_command.side_effect = OSError(errno.EIO, "I/O error")
        await runtime.connect_targets([device], {"ssh"})
        with pytest.raises(RuntimeBrokerError) as exc:
            await runtime.execute(device, "show clock")
        assert not isinstance(exc.value, RuntimeConnectionError)
        driver.remote_conn.transport.is_active.assert_called_once()
        driver.send_command.assert_called_once()
        connect.assert_called_once()
        await runtime.disconnect_targets()


@dataclass
class _GatedFakeBroker(_FakeBroker):
    """Fake broker that pauses operations behind per-call events."""

    connect_started: list[asyncio.Event] = field(default_factory=list)
    connect_releases: list[asyncio.Event] = field(default_factory=list)
    connect_errors: list[Exception | None] = field(default_factory=list)
    execute_started: list[asyncio.Event] = field(default_factory=list)
    execute_releases: list[asyncio.Event] = field(default_factory=list)
    execute_results: list[CommandResult | Exception] = field(default_factory=list)
    get_started: list[asyncio.Event] = field(default_factory=list)
    get_releases: list[asyncio.Event] = field(default_factory=list)
    get_results: list[CommandResult | Exception] = field(default_factory=list)

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        idx = self.connect_calls
        self.connect_calls += 1
        if idx < len(self.connect_started):
            self.connect_started[idx].set()
        if idx < len(self.connect_releases):
            await self.connect_releases[idx].wait()
        if idx < len(self.connect_errors):
            error = self.connect_errors[idx]
            if error is not None:
                raise error
        return ConnectionHandle(
            broker_id=self.broker_name,
            device_name=config.device_name,
            connection_type=self.broker_name,
            state=ConnectionState.CONNECTED,
        )

    async def execute(self, handle: ConnectionHandle, command: str) -> CommandResult:
        idx = self.execute_calls
        self.execute_calls += 1
        if idx < len(self.execute_started):
            self.execute_started[idx].set()
        if idx < len(self.execute_releases):
            await self.execute_releases[idx].wait()
        if idx < len(self.execute_results):
            outcome = self.execute_results[idx]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return CommandResult(output=f"{self.broker_name}:execute:{command}:{idx + 1}")

    async def get(
        self,
        handle: ConnectionHandle,
        path: str,
        **kwargs: object,
    ) -> CommandResult:
        idx = self.get_calls
        self.get_calls += 1
        if idx < len(self.get_started):
            self.get_started[idx].set()
        if idx < len(self.get_releases):
            await self.get_releases[idx].wait()
        if idx < len(self.get_results):
            outcome = self.get_results[idx]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return CommandResult(output=f"{self.broker_name}:get:{path}:{idx + 1}")


@pytest.mark.asyncio
async def test_caller_cancel_does_not_poison_or_cancel_sibling_execute() -> None:
    """Cancelling one execute waiter leaves siblings and future calls healthy."""
    started = asyncio.Event()
    release = asyncio.Event()
    ssh_fake = _GatedFakeBroker(
        "ssh",
        execute_started=[started],
        execute_releases=[release],
        execute_results=[CommandResult(output="v1")],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")
    await runtime.connect_targets([device], {BrokerType.SSH})

    caller_one = asyncio.create_task(runtime.execute(device, "show version"))
    await started.wait()
    caller_two = asyncio.create_task(runtime.execute(device, "show version"))
    await asyncio.sleep(0)

    caller_one.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller_one

    assert not caller_two.done()
    release.set()
    second = await caller_two

    assert second.output == "v1"
    assert ssh_fake.execute_calls == 1
    assert runtime._inflight_commands == {}

    third = await runtime.execute(device, "show version")
    assert third.output == "v1"
    assert third.cached is True
    assert ssh_fake.execute_calls == 1


@pytest.mark.asyncio
async def test_underlying_execute_task_cancel_cleans_inflight() -> None:
    """Cancelling the shared in-flight execute task does not poison the key."""
    started = asyncio.Event()
    release = asyncio.Event()
    ssh_fake = _GatedFakeBroker(
        "ssh",
        execute_started=[started],
        execute_releases=[release],
        execute_results=[CommandResult(output="never"), CommandResult(output="ok")],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")
    await runtime.connect_targets([device], {BrokerType.SSH})

    caller = asyncio.create_task(runtime.execute(device, "show version"))
    await started.wait()
    (inflight_task,) = runtime._inflight_commands.values()
    inflight_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await caller

    assert runtime._inflight_commands == {}

    result = await runtime.execute(device, "show version")
    assert result.output == "ok"
    assert ssh_fake.execute_calls == 2


@pytest.mark.asyncio
async def test_detached_failed_execute_logs_no_unhandled_exception() -> None:
    """A shielded execute task failing with no waiters leaves no loop errors."""
    started = asyncio.Event()
    release = asyncio.Event()
    ssh_fake = _GatedFakeBroker(
        "ssh",
        execute_started=[started],
        execute_releases=[release],
        execute_results=[CommandError("boom"), CommandResult(output="recovered")],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")
    await runtime.connect_targets([device], {BrokerType.SSH})

    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                runtime.execute(device, "show version"), timeout=0.01
            )
        await started.wait()
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        gc.collect()
    finally:
        loop.set_exception_handler(previous_handler)

    assert unhandled == []
    assert runtime._inflight_commands == {}

    result = await runtime.execute(device, "show version")
    assert result.output == "recovered"
    assert ssh_fake.execute_calls == 2


@pytest.mark.asyncio
async def test_caller_cancel_does_not_poison_or_cancel_sibling_connect() -> None:
    """Cancelling one connect waiter leaves siblings and future connects healthy."""
    started = asyncio.Event()
    release = asyncio.Event()
    ssh_fake = _GatedFakeBroker(
        "ssh",
        connect_started=[started],
        connect_releases=[release],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    caller_one = asyncio.create_task(
        runtime.connect_targets([device], {BrokerType.SSH})
    )
    await started.wait()
    caller_two = asyncio.create_task(
        runtime.connect_targets([device], {BrokerType.SSH})
    )
    await asyncio.sleep(0)

    caller_one.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller_one

    assert not caller_two.done()
    release.set()
    await caller_two

    assert ssh_fake.connect_calls == 1
    assert runtime._inflight_connections == {}
    result = await runtime.execute(device, "show version")
    assert result.output == "ssh:execute:show version:1"


@pytest.mark.asyncio
async def test_underlying_connect_task_cancel_cleans_inflight() -> None:
    """Cancelling the shared connect task cleans up _inflight_connections."""
    started = asyncio.Event()
    release = asyncio.Event()
    ssh_fake = _GatedFakeBroker(
        "ssh",
        connect_started=[started],
        connect_releases=[release],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    caller = asyncio.create_task(runtime.connect_targets([device], {BrokerType.SSH}))
    await started.wait()
    (inflight_task,) = runtime._inflight_connections.values()
    inflight_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await caller

    assert runtime._inflight_connections == {}

    await runtime.connect_targets([device], {BrokerType.SSH})
    assert ssh_fake.connect_calls == 2


@pytest.mark.asyncio
async def test_detached_failed_connect_logs_no_unhandled_exception() -> None:
    """A shielded connect task failing with no waiters leaves no loop errors."""
    started = asyncio.Event()
    release = asyncio.Event()
    ssh_fake = _GatedFakeBroker(
        "ssh",
        connect_started=[started],
        connect_releases=[release],
        connect_errors=[BrokerConnectionError("unreachable"), None],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")

    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                runtime.connect_targets([device], {BrokerType.SSH}), timeout=0.01
            )
        await started.wait()
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        gc.collect()
    finally:
        loop.set_exception_handler(previous_handler)

    assert unhandled == []
    assert runtime._inflight_connections == {}

    await runtime.connect_targets([device], {BrokerType.SSH})
    assert ssh_fake.connect_calls == 2


@pytest.mark.asyncio
async def test_bust_cache_while_inflight_starts_fresh_without_stale_overwrite() -> None:
    """bust_cache=True starts a new task and older completion cannot clobber it."""
    started_one, started_two = asyncio.Event(), asyncio.Event()
    release_one, release_two = asyncio.Event(), asyncio.Event()
    ssh_fake = _GatedFakeBroker(
        "ssh",
        execute_started=[started_one, started_two],
        execute_releases=[release_one, release_two],
        execute_results=[CommandResult(output="stale"), CommandResult(output="fresh")],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")
    await runtime.connect_targets([device], {BrokerType.SSH})

    caller_one = asyncio.create_task(runtime.execute(device, "show version"))
    await started_one.wait()
    (task_one,) = runtime._inflight_commands.values()

    caller_two = asyncio.create_task(
        runtime.execute(device, "show version", bust_cache=True)
    )
    await asyncio.sleep(0)
    (task_two,) = runtime._inflight_commands.values()
    assert task_two is not task_one

    caller_three = asyncio.create_task(runtime.execute(device, "show version"))
    await asyncio.sleep(0)

    release_one.set()
    stale = await caller_one
    assert stale.output == "stale"

    await started_two.wait()
    assert list(runtime._inflight_commands.values()) == [task_two]
    assert runtime._command_cache == {}

    release_two.set()
    fresh_two, fresh_three = await asyncio.gather(caller_two, caller_three)
    assert fresh_two.output == "fresh"
    assert fresh_three.output == "fresh"
    assert ssh_fake.execute_calls == 2

    cached = await runtime.execute(device, "show version")
    assert cached.output == "fresh"
    assert cached.cached is True
    assert ssh_fake.execute_calls == 2


@pytest.mark.asyncio
async def test_older_inflight_finishing_after_busted_task_does_not_clobber_cache() -> (
    None
):
    """An older detached task finishing last cannot overwrite the newer cache entry."""
    started_one, started_two = asyncio.Event(), asyncio.Event()
    release_one, release_two = asyncio.Event(), asyncio.Event()
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker("ssh"),
    )
    device = _device(protocol="ssh")
    await runtime.connect_targets([device], {BrokerType.SSH})

    calls = 0

    async def fake_run_operation(
        operation: object,
        *,
        lock_key: tuple[str, str],
        retry_on_loss: bool = False,
    ) -> CommandResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            started_one.set()
            await release_one.wait()
            return CommandResult(output="stale")
        started_two.set()
        await release_two.wait()
        return CommandResult(output="fresh")

    with patch.object(runtime, "_run_operation", side_effect=fake_run_operation):
        caller_one = asyncio.create_task(runtime.execute(device, "show version"))
        await started_one.wait()

        caller_two = asyncio.create_task(
            runtime.execute(device, "show version", bust_cache=True)
        )
        await started_two.wait()

        release_two.set()
        assert (await caller_two).output == "fresh"

        release_one.set()
        assert (await caller_one).output == "stale"

    cached = await runtime.execute(device, "show version")
    assert cached.output == "fresh"
    assert cached.cached is True
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalidation",
    ["clear_cache", "invalidate_execute_cache"],
)
async def test_invalidate_execute_while_inflight_prevents_stale_population(
    invalidation: str,
) -> None:
    """Invalidating during an in-flight execute prevents stale cache writes."""
    started = asyncio.Event()
    release = asyncio.Event()
    ssh_fake = _GatedFakeBroker(
        "ssh",
        execute_started=[started],
        execute_releases=[release],
        execute_results=[CommandResult(output="stale"), CommandResult(output="fresh")],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")
    await runtime.connect_targets([device], {BrokerType.SSH})

    caller = asyncio.create_task(runtime.execute(device, "show version"))
    await started.wait()

    if invalidation == "clear_cache":
        runtime.clear_cache()
    else:
        runtime.invalidate_execute_cache(target=device, command="show version")

    release.set()
    first = await caller
    assert first.output == "stale"
    assert runtime._command_cache == {}

    second = await runtime.execute(device, "show version")
    assert second.output == "fresh"
    assert second.cached is False
    assert ssh_fake.execute_calls == 2


@pytest.mark.asyncio
async def test_invalidate_get_while_inflight_prevents_stale_population() -> None:
    """Invalidating during an in-flight get prevents stale cache writes."""
    started = asyncio.Event()
    release = asyncio.Event()
    netconf_fake = _GatedFakeBroker(
        "netconf",
        get_started=[started],
        get_releases=[release],
        get_results=[CommandResult(output="stale"), CommandResult(output="fresh")],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.NETCONF},
        netconf_broker=_fake_broker_instance(netconf_fake),
    )
    device = _device(protocol="netconf")
    await runtime.connect_targets([device], {BrokerType.NETCONF})

    caller = asyncio.create_task(
        runtime.get(device, "/interfaces", datastore="running")
    )
    await started.wait()

    runtime.invalidate_get_cache(
        target=device,
        path="/interfaces",
        datastore="running",
    )

    release.set()
    first = await caller
    assert first.output == "stale"
    assert runtime._command_cache == {}

    second = await runtime.get(device, "/interfaces", datastore="running")
    assert second.output == "fresh"
    assert second.cached is False
    assert netconf_fake.get_calls == 2


@pytest.mark.asyncio
async def test_cache_hits_return_cached_true_and_isolated_copies() -> None:
    """Cache hits return cached=True and isolate mutable structured payloads."""
    ssh_fake = _GatedFakeBroker(
        "ssh",
        execute_results=[
            CommandResult(
                output="show version output",
                structured={"version": "1.0", "items": ["a"]},
                elapsed_ms=12.5,
                cached=False,
            )
        ],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")
    await runtime.connect_targets([device], {BrokerType.SSH})

    first = await runtime.execute(device, "show version")
    assert first.cached is False
    assert first.structured == {"version": "1.0", "items": ["a"]}
    first.structured["version"] = "mutated-by-first"
    first.structured["items"].append("x")

    second = await runtime.execute(device, "show version")
    assert second is not first
    assert second.cached is True
    assert second.output == "show version output"
    assert second.elapsed_ms == 12.5
    assert second.structured == {"version": "1.0", "items": ["a"]}
    second.structured["version"] = "mutated-by-second"
    second.structured["items"].append("y")

    third = await runtime.execute(device, "show version")
    assert third is not second
    assert third.cached is True
    assert third.structured == {"version": "1.0", "items": ["a"]}
    assert ssh_fake.execute_calls == 1


@pytest.mark.asyncio
async def test_coalesced_waiters_receive_isolated_copies() -> None:
    """Concurrent callers sharing one in-flight execute do not share mutable dicts."""
    started = asyncio.Event()
    release = asyncio.Event()
    ssh_fake = _GatedFakeBroker(
        "ssh",
        execute_started=[started],
        execute_releases=[release],
        execute_results=[
            CommandResult(
                output="ok",
                structured={"nested": ["orig"]},
                elapsed_ms=5.0,
            )
        ],
    )
    runtime = RuntimeBroker(
        required_brokers={BrokerType.SSH},
        ssh_broker=_fake_broker_instance(ssh_fake),
    )
    device = _device(protocol="ssh")
    await runtime.connect_targets([device], {BrokerType.SSH})

    caller_one = asyncio.create_task(runtime.execute(device, "show version"))
    await started.wait()
    caller_two = asyncio.create_task(runtime.execute(device, "show version"))
    await asyncio.sleep(0)
    release.set()

    first, second = await asyncio.gather(caller_one, caller_two)
    assert first is not second
    assert first.structured is not None
    first.structured["nested"].append("mutated")

    assert second.structured == {"nested": ["orig"]}
    cached = await runtime.execute(device, "show version")
    assert cached.cached is True
    assert cached.structured == {"nested": ["orig"]}
