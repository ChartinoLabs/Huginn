"""SSH connection broker using Scrapli or Netmiko.

This module provides an SSH broker implementation that can use either Scrapli
(``asyncssh`` transport, preferred on Linux/macOS) or Netmiko (Paramiko
transport, preferred on Windows) for device connectivity. The backend is
selected per-connection via the ``ssh_transport`` connection option or by
platform auto-detection. When ``ssh_transport`` is not set (or is ``auto``),
the broker uses Scrapli on non-Windows platforms and Netmiko on Windows.

Both backends expose the same ``ConnectionBrokerProtocolV1`` surface so that
jobs do not need to know which transport is in use.
"""

import asyncio
import logging
import re
import sys
import time
import uuid
from contextlib import suppress
from typing import Any

from huginn.brokers._netmiko_auth import (
    SSH_TRANSPORT_OPTION,
    VALID_SSH_TRANSPORTS,
    build_netmiko_device_dict,
)
from huginn.brokers._netmiko_errors import (
    translate_netmiko_command_error,
    translate_netmiko_open_error,
)
from huginn.brokers._scrapli_lifecycle import force_close_scrapli_driver
from huginn.brokers._ssh_platform import (
    COMMAND_SUFFIX,
    OS_TO_NETMIKO_DEVICE_TYPE,
    OS_TO_SCRAPLI_PLATFORM,
    SCRAPLI_ON_OPEN,
    get_netmiko_device_type,
    get_scrapli_platform,
)
from huginn.brokers.exceptions import (
    CommandError,
    ConfigurationError,
    ConnectionError,
    InvalidHandleError,
    NotConnectedError,
    TimeoutError,
)
from huginn.brokers.protocol import (
    CommandResult,
    ConnectionConfig,
    ConnectionHandle,
    ConnectionState,
)

# Re-export for backwards compatibility — tests and external code may import
# OS_TO_SCRAPLI_PLATFORM from huginn.brokers.ssh.
__all__ = ["SSHBroker", "OS_TO_SCRAPLI_PLATFORM", "OS_TO_NETMIKO_DEVICE_TYPE"]

PROTOCOL_VERSION = 1

# ---------------------------------------------------------------------------
# Optional imports — scrapli may be unavailable on Windows, netmiko may be
# unavailable on minimal Linux installs. Guard so the module always imports.
# ---------------------------------------------------------------------------
try:
    from scrapli import AsyncScrapli  # type: ignore[import-untyped]
    from scrapli.driver import AsyncGenericDriver  # type: ignore[import-untyped]
    from scrapli.driver.network import AsyncNetworkDriver  # type: ignore[import-untyped]
    from scrapli.exceptions import (  # type: ignore[import-untyped]
        ScrapliConnectionError,
        ScrapliConnectionNotOpened,
        ScrapliTimeout,
    )

    _SCRAPLI_AVAILABLE = True
except ImportError:
    AsyncScrapli = None  # type: ignore[assignment]
    AsyncGenericDriver = None  # type: ignore[assignment]
    AsyncNetworkDriver = None  # type: ignore[assignment]
    ScrapliConnectionError = Exception  # type: ignore[assignment]
    ScrapliConnectionNotOpened = Exception  # type: ignore[assignment]
    ScrapliTimeout = Exception  # type: ignore[assignment]
    _SCRAPLI_AVAILABLE = False

try:
    from huginn.brokers._scrapli_auth import build_auth_kwargs  # noqa: F401
    from huginn.brokers._scrapli_errors import translate_open_error

    _SCRAPLI_HELPERS_AVAILABLE = True
except ImportError:
    build_auth_kwargs = None  # type: ignore[assignment]
    translate_open_error = None  # type: ignore[assignment]
    _SCRAPLI_HELPERS_AVAILABLE = False

try:
    from netmiko import ConnectHandler  # type: ignore[import-untyped]

    _NETMIKO_AVAILABLE = True
except ImportError:
    ConnectHandler = None  # type: ignore[assignment]
    _NETMIKO_AVAILABLE = False


def _netmiko_expect_pattern(expect: str) -> str | None:
    """Convert a Scrapli-style interactive expect string to a Netmiko regex.

    Matches Scrapli's ``_get_prompt_pattern`` semantics:

    * Empty string ``""`` returns ``None`` so Netmiko waits for the normal
      device prompt instead of matching immediately at index 0.
    * Strings anchored with both ``^`` and ``$`` are treated as regular
      expressions and returned unchanged.
    * All other strings are escaped with ``re.escape`` so literal prompts
      containing regex metacharacters (e.g. ``[confirm]``, ``[]?``) match
      literally.
    """
    if not expect:
        return None
    if expect.startswith("^") and expect.endswith("$"):
        return expect
    return re.escape(expect)


class SSHBroker:
    """SSH connection broker using Scrapli or Netmiko.

    This broker manages SSH connections to network devices. It supports two
    interchangeable backends:

    * **Scrapli** (``asyncssh`` transport) — preferred on Linux/macOS, fully
      async, best performance.
    * **Netmiko** (Paramiko transport) — preferred on Windows, sync calls
      wrapped in ``asyncio.to_thread`` so the broker's ``async`` API is
      preserved.

    Backend selection:

    * ``ssh_transport: scrapli`` — always use Scrapli; fail if unavailable.
    * ``ssh_transport: netmiko`` — always use Netmiko; fail if unavailable.
    * ``ssh_transport: auto`` (or omitted) — use Netmiko on ``win32``, Scrapli
      elsewhere; fall back to the other backend if the preferred one is not
      installed.

    The broker maps testbed OS identifiers to Scrapli platform strings and
    Netmiko device_type strings:

    * ios → cisco_iosxe (scrapli) / cisco_ios (netmiko)
    * iosxe → cisco_iosxe / cisco_ios
    * nxos → cisco_nxos / cisco_nxos
    * aci → cisco_nxos / cisco_nxos (ACI leaf and spine switches)
    * iosxr → cisco_iosxr / cisco_xr
    * eos → arista_eos / arista_eos
    * junos → juniper_junos / juniper

    Attributes:
        PROTOCOL_VERSION: The protocol version this broker implements.
    """

    PROTOCOL_VERSION: int = PROTOCOL_VERSION

    def __init__(self, broker_id: str | None = None) -> None:
        """Initialize the SSH broker.

        Args:
            broker_id: Optional unique identifier for this broker instance.
                      If not provided, a UUID will be generated.
        """
        self._broker_id = broker_id or str(uuid.uuid4())
        # Connections hold either AsyncNetworkDriver (scrapli) or
        # BaseConnection (netmiko). Typed as Any for compatibility.
        self._connections: dict[str, Any] = {}
        self._configs: dict[str, ConnectionConfig] = {}
        # Which backend each device is connected through.
        self._backends: dict[str, str] = {}

    @property
    def name(self) -> str:
        """Return the broker name."""
        return "ssh"

    @property
    def connection_type(self) -> str:
        """Return the connection type this broker handles."""
        return "ssh"

    def capabilities(self) -> set[str]:
        """Return the set of capabilities this broker supports.

        Returns:
            Set containing 'execute', 'configure', 'get', and 'edit'.
        """
        return {"execute", "configure", "get", "edit"}

    def cache_key(self, operation: str, **kwargs: Any) -> str | None:  # noqa: ANN401
        """Generate a cache key for the given operation.

        Execute operations are cacheable by command. Configure operations
        are not cacheable since they modify device state.

        Args:
            operation: The operation type.
            **kwargs: Operation-specific arguments.

        Returns:
            The command string for execute operations, None for configure.
        """
        if operation == "execute":
            return kwargs.get("command")
        return None

    # ------------------------------------------------------------------
    # Platform helpers — exposed for tests / backwards compatibility.
    # ------------------------------------------------------------------

    def _get_scrapli_platform(self, os: str | None) -> str:
        """Map testbed OS identifier to Scrapli platform string.

        Args:
            os: The testbed OS identifier (e.g., "nxos", "iosxe").

        Returns:
            The Scrapli platform string (e.g., "cisco_nxos").

        Raises:
            ConnectionError: If the OS is not provided or not supported.
        """
        return get_scrapli_platform(os)

    def _get_netmiko_device_type(self, os: str | None) -> str:
        """Map testbed OS identifier to Netmiko device_type string.

        Args:
            os: The testbed OS identifier (e.g., "nxos", "iosxe").

        Returns:
            The Netmiko device_type string (e.g., "cisco_ios").

        Raises:
            ConnectionError: If the OS is not provided or not supported.
        """
        return get_netmiko_device_type(os)

    # ------------------------------------------------------------------
    # Backend selection
    # ------------------------------------------------------------------

    def _select_backend(self, options: dict[str, Any]) -> str:  # noqa: C901
        """Decide which backend to use for a connection.

        Args:
            options: The connection options dict (from ``ConnectionConfig``).

        Returns:
            ``"scrapli"`` or ``"netmiko"``.

        Raises:
            ConnectionError: If the requested backend is not available or the
                ``ssh_transport`` option is invalid.
        """
        requested = options.get(SSH_TRANSPORT_OPTION, "auto")
        if requested not in VALID_SSH_TRANSPORTS:
            raise ConnectionError(
                f"Connection option '{SSH_TRANSPORT_OPTION}' must be one of "
                f"{', '.join(sorted(VALID_SSH_TRANSPORTS))}, got {requested!r}"
            )

        if requested == "scrapli":
            if not _SCRAPLI_AVAILABLE or not _SCRAPLI_HELPERS_AVAILABLE:
                raise ConnectionError(
                    "SSH transport 'scrapli' was requested but scrapli is not "
                    "installed. Install with 'pip install scrapli[asyncssh]' or "
                    "use ssh_transport: netmiko."
                )
            return "scrapli"

        if requested == "netmiko":
            if not _NETMIKO_AVAILABLE:
                raise ConnectionError(
                    "SSH transport 'netmiko' was requested but netmiko is not "
                    "installed. Install with 'pip install netmiko' or "
                    "use ssh_transport: auto."
                )
            return "netmiko"

        # auto — prefer Netmiko on Windows, Scrapli elsewhere, with fallback.
        if sys.platform.startswith("win"):
            if _NETMIKO_AVAILABLE:
                return "netmiko"
            if _SCRAPLI_AVAILABLE and _SCRAPLI_HELPERS_AVAILABLE:
                return "scrapli"
            raise ConnectionError(
                "No SSH transport available on Windows. Install netmiko "
                "('pip install netmiko') or scrapli ('pip install scrapli[asyncssh]')."
            )
        else:
            # Linux / macOS — prefer Scrapli.
            if _SCRAPLI_AVAILABLE and _SCRAPLI_HELPERS_AVAILABLE:
                return "scrapli"
            if _NETMIKO_AVAILABLE:
                return "netmiko"
            raise ConnectionError(
                "No SSH transport available. Install scrapli "
                "('pip install scrapli[asyncssh]') or netmiko "
                "('pip install netmiko')."
            )

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        """Establish an SSH connection to a device.

        Args:
            config: Connection configuration including host, port, credentials, os.

        Returns:
            A handle representing the connection.

        Raises:
            ConnectionError: If connection cannot be established or OS unsupported.
            AuthenticationError: If authentication fails.
            TimeoutError: If opening the connection times out.
        """
        backend = self._select_backend(config.options)

        if backend == "scrapli":
            return await self._connect_scrapli(config)
        else:
            return await self._connect_netmiko(config)

    async def _connect_scrapli(self, config: ConnectionConfig) -> ConnectionHandle:
        """Connect via Scrapli (asyncssh)."""
        if (
            AsyncScrapli is None
            or AsyncGenericDriver is None
            or build_auth_kwargs is None
            or translate_open_error is None
        ):
            raise ConnectionError("Scrapli SSH backend is unavailable")

        platform = self._get_scrapli_platform(config.os)

        driver_kwargs: dict[str, Any] = {
            "host": config.host,
            "port": config.port,
            "transport": "asyncssh",
        }
        # AsyncScrapli's factory has no "generic" platform, so build that
        # driver directly.
        driver_class = AsyncGenericDriver if platform == "generic" else AsyncScrapli
        if driver_class is AsyncScrapli:
            driver_kwargs["platform"] = platform
        on_open_command = SCRAPLI_ON_OPEN.get(config.os or "")
        if on_open_command:

            async def on_open(conn: Any) -> None:  # noqa: ANN401
                await conn.send_command(on_open_command)

            driver_kwargs["on_open"] = on_open

        # Filter out ssh_transport itself so it does not leak to the driver.
        filtered_options = {
            k: v for k, v in config.options.items() if k != SSH_TRANSPORT_OPTION
        }
        driver_kwargs.update(build_auth_kwargs(config.credentials, filtered_options))

        driver = driver_class(**driver_kwargs)

        try:
            await driver.open()
        except BaseException as e:
            force_close_scrapli_driver(driver)
            if isinstance(e, Exception):
                raise translate_open_error(e, host=config.host) from e
            raise

        previous = self._connections.pop(config.device_name, None)
        previous_backend = self._backends.pop(config.device_name, "scrapli")
        if previous is not None:
            try:
                await self._close_connection(
                    config.device_name, previous, previous_backend
                )
            except BaseException:
                force_close_scrapli_driver(driver)
                raise

        self._connections[config.device_name] = driver
        self._configs[config.device_name] = config
        self._backends[config.device_name] = "scrapli"

        return ConnectionHandle(
            broker_id=self._broker_id,
            device_name=config.device_name,
            connection_type=self.connection_type,
            state=ConnectionState.CONNECTED,
            metadata={"host": config.host, "port": config.port, "backend": "scrapli"},
        )

    async def _connect_netmiko(self, config: ConnectionConfig) -> ConnectionHandle:
        """Connect via Netmiko (Paramiko) — blocking calls wrapped in to_thread."""
        if ConnectHandler is None:
            raise ConnectionError("Netmiko SSH backend is unavailable")

        device_type = self._get_netmiko_device_type(config.os)

        # build_netmiko_device_dict handles ssh_transport, use_default_keys,
        # host key verification options, and dropping Scrapli-only keys.
        device = build_netmiko_device_dict(
            host=config.host,
            port=config.port,
            device_type=device_type,
            credentials=config.credentials,
            options=config.options,
        )

        try:
            # Netmiko's ConnectHandler is blocking — run in thread pool so we
            # do not block the event loop.
            conn = await asyncio.to_thread(ConnectHandler, **device)
        except Exception as e:
            raise translate_netmiko_open_error(e, host=config.host) from e

        previous = self._connections.pop(config.device_name, None)
        previous_backend = self._backends.pop(config.device_name, "scrapli")
        if previous is not None:
            try:
                await self._close_connection(
                    config.device_name, previous, previous_backend
                )
            except BaseException:
                with suppress(Exception):
                    await asyncio.to_thread(conn.disconnect)
                raise

        self._connections[config.device_name] = conn
        self._configs[config.device_name] = config
        self._backends[config.device_name] = "netmiko"

        return ConnectionHandle(
            broker_id=self._broker_id,
            device_name=config.device_name,
            connection_type=self.connection_type,
            state=ConnectionState.CONNECTED,
            metadata={"host": config.host, "port": config.port, "backend": "netmiko"},
        )

    async def _close_connection(
        self,
        device_name: str,
        driver: Any,  # noqa: ANN401
        backend: str,
    ) -> None:
        """Close an SSH driver cleanly, force-closing Scrapli transport/channel."""
        if backend == "scrapli":
            try:
                await driver.close()
            except (
                ScrapliConnectionNotOpened,
                ScrapliConnectionError,
                ScrapliTimeout,
                BrokenPipeError,
            ) as error:
                logging.getLogger(__name__).warning(
                    "SSH channel for %s failed to close cleanly: %s",
                    device_name,
                    error,
                )
            finally:
                force_close_scrapli_driver(driver)
        else:
            # Netmiko — sync disconnect; wrap in to_thread for consistency
            # (disconnect is fast but may do I/O).
            try:
                await asyncio.to_thread(driver.disconnect)
            except Exception as error:
                logging.getLogger(__name__).warning(
                    "Failed to close Netmiko session for %s: %s",
                    device_name,
                    error,
                )

    async def disconnect(self, handle: ConnectionHandle) -> None:
        """Disconnect from a device.

        Args:
            handle: The connection handle to disconnect.

        Raises:
            InvalidHandleError: If the handle is invalid.
        """
        if handle.device_name not in self._connections:
            raise InvalidHandleError(f"No connection found for {handle.device_name}")

        driver = self._connections.pop(handle.device_name)
        self._configs.pop(handle.device_name, None)
        backend = self._backends.pop(handle.device_name, "scrapli")

        await self._close_connection(handle.device_name, driver, backend)

    async def is_alive(self, handle: ConnectionHandle) -> bool:
        """Check if a connection is still alive.

        Args:
            handle: The connection handle to check.

        Returns:
            True if the connection is alive, False otherwise.
        """
        if handle.device_name not in self._connections:
            return False

        driver = self._connections[handle.device_name]
        if self._backends.get(handle.device_name) == "netmiko":
            # Netmiko's is_alive writes a NUL that IOS-XE can echo as a prompt.
            channel = driver.remote_conn
            if channel is None or channel.closed:
                return False
            transport = channel.transport
            return transport is not None and transport.is_active()
        return driver.isalive()

    async def reconnect(self, handle: ConnectionHandle) -> ConnectionHandle:
        """Reconnect an existing connection.

        Args:
            handle: The connection handle to reconnect.

        Returns:
            A new handle for the reconnected session.

        Raises:
            InvalidHandleError: If no config exists for this handle.
            ConnectionError: If reconnection fails.
        """
        if handle.device_name not in self._configs:
            raise InvalidHandleError(f"No configuration found for {handle.device_name}")

        if handle.device_name in self._connections:
            driver = self._connections.pop(handle.device_name)
            backend = self._backends.pop(handle.device_name, "scrapli")
            if backend == "scrapli":
                # Avoid driver.close() here: Scrapli's on_close hook calls
                # get_prompt() and can stall for timeout_ops (30s) on a dead
                # or wedged session.
                force_close_scrapli_driver(driver)
            else:
                try:
                    await asyncio.to_thread(driver.disconnect)
                except Exception:
                    pass  # nosec B110 - intentional: best-effort cleanup during reconnect

        config = self._configs[handle.device_name]
        return await self.connect(config)

    # ------------------------------------------------------------------
    # Operations — dispatched by backend
    # ------------------------------------------------------------------

    async def execute(
        self,
        handle: ConnectionHandle,
        command: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        """Execute a command on the device.

        Args:
            handle: The connection handle.
            command: The command to execute.
            **kwargs: Additional execution options (timeout_ops, etc.).

        Returns:
            The command result with output and timing.

        Raises:
            NotConnectedError: If not connected.
            TimeoutError: If the command times out.
            CommandError: If command execution fails.
        """
        if handle.device_name not in self._connections:
            raise NotConnectedError(f"Not connected to {handle.device_name}")

        suffix = COMMAND_SUFFIX.get(self._configs[handle.device_name].os or "")
        if suffix and not command.endswith(suffix):
            command += suffix

        backend = self._backends.get(handle.device_name, "scrapli")
        if backend == "netmiko":
            return await self._execute_netmiko(handle, command, **kwargs)
        return await self._execute_scrapli(handle, command, **kwargs)

    async def _execute_scrapli(
        self,
        handle: ConnectionHandle,
        command: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        driver = self._connections[handle.device_name]
        start_time = time.monotonic()
        try:
            response = await driver.send_command(command, **kwargs)
        except ScrapliTimeout as e:
            raise TimeoutError(f"Command timed out on {handle.device_name}: {e}") from e
        except Exception as e:
            raise CommandError(f"Command failed on {handle.device_name}: {e}") from e
        elapsed_ms = (time.monotonic() - start_time) * 1000

        return CommandResult(
            output=response.result,
            elapsed_ms=elapsed_ms,
            cached=False,
        )

    async def _execute_netmiko(
        self,
        handle: ConnectionHandle,
        command: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        driver = self._connections[handle.device_name]
        # Map Scrapli's timeout_ops to Netmiko's read_timeout for compat.
        if "timeout_ops" in kwargs and "read_timeout" not in kwargs:
            kwargs = dict(kwargs)
            kwargs["read_timeout"] = kwargs.pop("timeout_ops")

        start_time = time.monotonic()
        try:
            output = await asyncio.to_thread(driver.send_command, command, **kwargs)
        except Exception as e:
            # Distinguish timeout from other failures.
            if e.__class__.__name__ in ("ReadTimeout", "ReadException"):
                raise TimeoutError(
                    f"Command timed out on {handle.device_name}: {e}"
                ) from e
            raise translate_netmiko_command_error(e, host=handle.device_name) from e
        elapsed_ms = (time.monotonic() - start_time) * 1000

        return CommandResult(
            output=output,
            elapsed_ms=elapsed_ms,
            cached=False,
        )

    async def send_interactive(
        self,
        handle: ConnectionHandle,
        interact_events: list[tuple[str, str]] | list[tuple[str, str, bool]],
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        """Execute an interactive command sequence on the device.

        Uses Scrapli's ``send_interactive`` or Netmiko's ``send_command``
        with expect_string per step.

        Args:
            handle: The connection handle.
            interact_events: List of (input, expected_prompt) or
                (input, expected_prompt, hidden) tuples.
            **kwargs: Additional options passed to the driver's interactive
                method.

        Returns:
            The command result with combined output and timing.
        """
        if handle.device_name not in self._connections:
            raise NotConnectedError(f"Not connected to {handle.device_name}")

        backend = self._backends.get(handle.device_name, "scrapli")
        if backend == "netmiko":
            return await self._send_interactive_netmiko(
                handle, interact_events, **kwargs
            )
        return await self._send_interactive_scrapli(handle, interact_events, **kwargs)

    async def _send_interactive_scrapli(
        self,
        handle: ConnectionHandle,
        interact_events: list[tuple[str, str]] | list[tuple[str, str, bool]],
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        driver = self._connections[handle.device_name]
        start_time = time.monotonic()
        try:
            response = await driver.send_interactive(
                interact_events=interact_events, **kwargs
            )
        except ScrapliTimeout as e:
            raise TimeoutError(
                f"Interactive command timed out on {handle.device_name}: {e}"
            ) from e
        except Exception as e:
            raise CommandError(
                f"Interactive command failed on {handle.device_name}: {e}"
            ) from e
        elapsed_ms = (time.monotonic() - start_time) * 1000

        return CommandResult(
            output=response.result,
            elapsed_ms=elapsed_ms,
            cached=False,
        )

    async def _send_interactive_netmiko(
        self,
        handle: ConnectionHandle,
        interact_events: list[tuple[str, str]] | list[tuple[str, str, bool]],
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        """Emulate Scrapli's send_interactive with Netmiko.

        Each ``(input, expect)`` or ``(input, expect, hidden)`` tuple is sent
        via ``send_command`` with ``expect_string`` translated as follows:

        * An empty ``expect`` (``""``) passes ``expect_string=None`` so Netmiko
          waits for the normal device prompt instead of matching at index 0.
        * Prompts anchored with both ``^`` and ``$`` are treated as regex
          patterns and passed verbatim; all other prompts are escaped with
          ``re.escape`` so literal characters like ``[confirm]`` or ``[]?`` do
          not act as regex syntax.
        * When ``hidden`` is ``True`` (e.g., passwords that the device does not
          echo), ``cmd_verify=False`` is set unless the caller explicitly
          provided ``cmd_verify``.
        * Scrapli's ``timeout_ops`` kwarg is translated to Netmiko's
          ``read_timeout`` and removed from forwarded kwargs.
        """
        driver = self._connections[handle.device_name]
        netmiko_kwargs = dict(kwargs)
        if "timeout_ops" in netmiko_kwargs:
            netmiko_kwargs.setdefault("read_timeout", netmiko_kwargs.pop("timeout_ops"))

        start_time = time.monotonic()
        combined = ""
        try:
            for event in interact_events:
                if len(event) == 2:
                    cmd, expect = event  # type: ignore[misc]
                    hidden = False
                else:
                    cmd, expect, hidden = event  # type: ignore[misc]
                step_kwargs = dict(netmiko_kwargs)
                if hidden:
                    step_kwargs.setdefault("cmd_verify", False)
                chunk = await asyncio.to_thread(
                    driver.send_command,
                    cmd,
                    expect_string=_netmiko_expect_pattern(expect),
                    strip_prompt=False,
                    strip_command=False,
                    **step_kwargs,
                )
                combined += chunk
        except Exception as e:
            if e.__class__.__name__ == "ReadTimeout":
                raise TimeoutError(
                    f"Interactive command timed out on {handle.device_name}: {e}"
                ) from e
            raise CommandError(
                f"Interactive command failed on {handle.device_name}: {e}"
            ) from e
        elapsed_ms = (time.monotonic() - start_time) * 1000

        return CommandResult(
            output=combined,
            elapsed_ms=elapsed_ms,
            cached=False,
        )

    async def configure(
        self,
        handle: ConnectionHandle,
        commands: list[str],
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        """Send configuration commands to the device.

        Args:
            handle: The connection handle.
            commands: List of configuration commands.
            **kwargs: Additional configuration options.

        Returns:
            The configuration result with combined output.

        Raises:
            NotConnectedError: If not connected.
            ConfigurationError: If configuration fails.
        """
        if handle.device_name not in self._connections:
            raise NotConnectedError(f"Not connected to {handle.device_name}")

        backend = self._backends.get(handle.device_name, "scrapli")
        if backend == "netmiko":
            return await self._configure_netmiko(handle, commands, **kwargs)
        return await self._configure_scrapli(handle, commands, **kwargs)

    async def _configure_scrapli(
        self,
        handle: ConnectionHandle,
        commands: list[str],
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        driver = self._connections[handle.device_name]
        start_time = time.monotonic()
        try:
            response = await driver.send_configs(commands, **kwargs)
        except ScrapliTimeout as e:
            raise TimeoutError(
                f"Configuration timed out on {handle.device_name}: {e}"
            ) from e
        except Exception as e:
            raise ConfigurationError(
                f"Configuration failed on {handle.device_name}: {e}"
            ) from e
        elapsed_ms = (time.monotonic() - start_time) * 1000

        combined_output = "\n".join(r.result for r in response)

        return CommandResult(
            output=combined_output,
            elapsed_ms=elapsed_ms,
            cached=False,
        )

    async def _configure_netmiko(
        self,
        handle: ConnectionHandle,
        commands: list[str],
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        driver = self._connections[handle.device_name]
        # Translate Scrapli's timeout_ops to Netmiko's read_timeout.
        if "timeout_ops" in kwargs and "read_timeout" not in kwargs:
            kwargs = dict(kwargs)
            kwargs["read_timeout"] = kwargs.pop("timeout_ops")

        start_time = time.monotonic()
        try:
            output = await asyncio.to_thread(driver.send_config_set, commands, **kwargs)
        except Exception as e:
            if e.__class__.__name__ == "ReadTimeout":
                raise TimeoutError(
                    f"Configuration timed out on {handle.device_name}: {e}"
                ) from e
            raise translate_netmiko_command_error(
                e, host=handle.device_name, kind="Configuration"
            ) from e
        elapsed_ms = (time.monotonic() - start_time) * 1000

        return CommandResult(
            output=output,
            elapsed_ms=elapsed_ms,
            cached=False,
        )

    async def get(
        self,
        handle: ConnectionHandle,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        """Perform a GET operation by executing a show command.

        This method treats the path parameter as a command to execute,
        typically a "show" command for retrieving device state.

        Args:
            handle: The connection handle.
            path: The command to execute (e.g., "show interfaces").
            **kwargs: Additional options passed to execute().

        Returns:
            The command result with output and timing.

        Raises:
            NotConnectedError: If not connected.
            TimeoutError: If the command times out.
            CommandError: If command execution fails.
        """
        return await self.execute(handle, path, **kwargs)

    async def edit(
        self,
        handle: ConnectionHandle,
        config: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        """Perform an edit operation by sending configuration commands.

        This method parses the config string into individual commands
        (split by newlines) and delegates to configure().

        Args:
            handle: The connection handle.
            config: Configuration commands as a newline-separated string.
            **kwargs: Additional options passed to configure().

        Returns:
            The configuration result with combined output.

        Raises:
            NotConnectedError: If not connected.
            ConfigurationError: If configuration fails.
        """
        commands = [cmd.strip() for cmd in config.strip().split("\n") if cmd.strip()]
        return await self.configure(handle, commands, **kwargs)
