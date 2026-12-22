"""NETCONF connection broker using scrapli_netconf.

This module provides a NETCONF broker implementation that uses scrapli_netconf
for NETCONF protocol connectivity. It supports get and edit-config operations.
"""

import logging
import time
import uuid
from typing import Any

from scrapli.exceptions import (
    ScrapliConnectionError,
    ScrapliConnectionNotOpened,
    ScrapliTimeout,
)
from scrapli_netconf import AsyncNetconfDriver
from scrapli_netconf.response import NetconfResponse

from huginn.brokers._scrapli_auth import build_auth_kwargs
from huginn.brokers._scrapli_errors import translate_open_error
from huginn.brokers._scrapli_lifecycle import force_close_scrapli_driver
from huginn.brokers.exceptions import (
    CapabilityError,
    ConfigurationError,
    ConnectionError,
    InvalidHandleError,
    NotConnectedError,
    OperationError,
    TimeoutError,
)
from huginn.brokers.protocol import (
    CommandResult,
    ConnectionConfig,
    ConnectionHandle,
    ConnectionState,
)

PROTOCOL_VERSION = 1

# Testbed OS identifiers the NETCONF broker accepts. scrapli_netconf's driver
# takes no platform argument, so the OS is validated but not passed through.
SUPPORTED_OS: frozenset[str] = frozenset({"ios", "iosxe", "iosxr", "junos", "nxos"})


class NETCONFBroker:
    """NETCONF connection broker using scrapli_netconf.

    This broker manages NETCONF connections to network devices using
    scrapli_netconf's AsyncNetconfDriver. It supports get and edit-config
    operations following the NETCONF protocol (RFC 6241).

    The broker accepts the testbed OS identifiers ios, iosxe, iosxr, junos
    and nxos, and rejects any other value.

    Attributes:
        PROTOCOL_VERSION: The protocol version this broker implements.
    """

    PROTOCOL_VERSION: int = PROTOCOL_VERSION

    def __init__(self, broker_id: str | None = None) -> None:
        """Initialize the NETCONF broker.

        Args:
            broker_id: Optional unique identifier for this broker instance.
                      If not provided, a UUID will be generated.
        """
        self._broker_id = broker_id or str(uuid.uuid4())
        self._connections: dict[str, AsyncNetconfDriver] = {}
        self._configs: dict[str, ConnectionConfig] = {}

    @property
    def name(self) -> str:
        """Return the broker name."""
        return "netconf"

    @property
    def connection_type(self) -> str:
        """Return the connection type this broker handles."""
        return "netconf"

    def capabilities(self) -> set[str]:
        """Return the set of capabilities this broker supports.

        Returns:
            Set containing 'get' and 'edit' for NETCONF operations.
        """
        return {"get", "edit"}

    def cache_key(self, operation: str, **kwargs: Any) -> str | None:  # noqa: ANN401
        """Generate a cache key for the given operation.

        GET operations are cacheable by filter/path. Edit operations
        are not cacheable since they modify device configuration.

        Args:
            operation: The operation type.
            **kwargs: Operation-specific arguments.

        Returns:
            The filter or path for get operations, None for edit.
        """
        if operation == "get":
            # Use filter or path as cache key
            return kwargs.get("filter") or kwargs.get("path")
        return None

    def _validate_os(self, os: str | None) -> None:
        """Check that the testbed OS identifier is supported for NETCONF.

        Args:
            os: The testbed OS identifier (e.g., "nxos", "iosxe").

        Raises:
            ConnectionError: If the OS is not provided or not supported.
        """
        if os is None:
            raise ConnectionError("OS must be specified in connection config")

        if os not in SUPPORTED_OS:
            supported = ", ".join(sorted(SUPPORTED_OS))
            raise ConnectionError(f"Unsupported OS '{os}'. Supported: {supported}")

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        """Establish a NETCONF connection to a device.

        Args:
            config: Connection configuration including host, port, credentials, os.

        Returns:
            A handle representing the connection.

        Raises:
            ConnectionError: If connection cannot be established or OS unsupported.
            AuthenticationError: If authentication fails.
            TimeoutError: If opening the connection times out.
        """
        self._validate_os(config.os)

        # Default NETCONF port is 830
        port = config.port if config.port != 22 else 830

        driver_kwargs: dict[str, Any] = {
            "host": config.host,
            "port": port,
            "transport": "asyncssh",
        }

        # Credentials and connection options; without a private key, asyncssh
        # is told to offer no keys (see build_auth_kwargs).
        driver_kwargs.update(build_auth_kwargs(config.credentials, config.options))

        driver = AsyncNetconfDriver(**driver_kwargs)

        try:
            await driver.open()
        except BaseException as e:
            force_close_scrapli_driver(driver)
            if isinstance(e, Exception):
                raise translate_open_error(e, host=config.host) from e
            raise

        previous = self._connections.pop(config.device_name, None)
        if previous is not None:
            try:
                await self._close_driver(config.device_name, previous)
            except BaseException:
                force_close_scrapli_driver(driver)
                raise

        self._connections[config.device_name] = driver
        self._configs[config.device_name] = config

        # Extract server capabilities if available
        server_capabilities = []
        if hasattr(driver, "server_capabilities") and driver.server_capabilities:
            server_capabilities = list(driver.server_capabilities)

        return ConnectionHandle(
            broker_id=self._broker_id,
            device_name=config.device_name,
            connection_type=self.connection_type,
            state=ConnectionState.CONNECTED,
            metadata={
                "host": config.host,
                "port": port,
                "server_capabilities": server_capabilities,
            },
        )

    async def _close_driver(self, device_name: str, driver: AsyncNetconfDriver) -> None:
        """Close a NETCONF driver cleanly, always force-closing transport/channel."""
        try:
            await driver.close()
        except (
            ScrapliConnectionNotOpened,
            ScrapliConnectionError,
            ScrapliTimeout,
            BrokenPipeError,
        ) as error:
            logging.getLogger(__name__).warning(
                "NETCONF channel for %s failed to close cleanly: %s",
                device_name,
                error,
            )
        finally:
            force_close_scrapli_driver(driver)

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
        await self._close_driver(handle.device_name, driver)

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
            try:
                await driver.close()
            except Exception:
                pass  # nosec B110 - intentional: best-effort cleanup during reconnect
            finally:
                force_close_scrapli_driver(driver)

        config = self._configs[handle.device_name]
        return await self.connect(config)

    @staticmethod
    def _raise_if_failed(
        response: NetconfResponse,
        *,
        operation: str,
        device_name: str,
        error_cls: type[ConfigurationError] | type[OperationError],
    ) -> None:
        """Raise a broker exception if a NETCONF response indicates an RPC error.

        Args:
            response: The NETCONF response returned by scrapli_netconf.
            operation: Operation name included in the error message.
            device_name: Target device name included in the error message.
            error_cls: Exception class to raise when the response failed.

        Raises:
            ConfigurationError: If response failed and error_cls is ConfigurationError.
            OperationError: If response failed and error_cls is OperationError.
        """
        if not response.failed:
            return

        error_messages = getattr(response, "error_messages", None)
        if isinstance(error_messages, (list, tuple)):
            messages = [str(msg).strip() for msg in error_messages if str(msg).strip()]
            detail = "; ".join(messages) if messages else response.result
        else:
            detail = response.result

        raise error_cls(f"{operation} failed on {device_name}: {detail}")

    async def execute(
        self,
        handle: ConnectionHandle,
        command: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        """Execute a raw RPC command.

        This method sends a raw NETCONF RPC and returns the response.
        For standard operations, prefer get() or edit().

        Args:
            handle: The connection handle.
            command: The RPC XML to execute.
            **kwargs: Additional options.

        Returns:
            The RPC result with XML response.

        Raises:
            NotConnectedError: If not connected.
            TimeoutError: If the RPC times out.
            OperationError: If RPC execution fails.
        """
        if handle.device_name not in self._connections:
            raise NotConnectedError(f"Not connected to {handle.device_name}")

        driver = self._connections[handle.device_name]

        start_time = time.monotonic()
        try:
            response = await driver.rpc(filter_=command)
            elapsed_ms = (time.monotonic() - start_time) * 1000

            self._raise_if_failed(
                response,
                operation="RPC",
                device_name=handle.device_name,
                error_cls=OperationError,
            )

            return CommandResult(
                output=response.result,
                elapsed_ms=elapsed_ms,
                cached=False,
            )
        except OperationError:
            raise
        except ScrapliTimeout as e:
            raise TimeoutError(f"RPC timed out on {handle.device_name}: {e}") from e
        except Exception as e:
            raise OperationError(f"RPC failed on {handle.device_name}: {e}") from e

    async def configure(
        self,
        handle: ConnectionHandle,
        commands: list[str],
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        """Send configuration commands.

        NETCONF broker does not support CLI-style configure operations.
        Use edit() for NETCONF edit-config operations.

        Args:
            handle: The connection handle.
            commands: List of configuration commands.
            **kwargs: Additional options.

        Raises:
            CapabilityError: Always, as NETCONF uses edit-config instead.
        """
        raise CapabilityError(
            "NETCONF broker does not support configure. Use edit() instead."
        )

    async def get(
        self,
        handle: ConnectionHandle,
        path: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        """Perform a NETCONF get or get-config operation.

        Args:
            handle: The connection handle.
            path: XPath filter or subtree filter for the get operation.
            **kwargs: Additional options:
                - source: Config datastore ("running", "candidate", "startup").
                         If not specified, uses get (operational + config data).
                - filter_type: "xpath" or "subtree" (default: "subtree").

        Returns:
            CommandResult with XML response.

        Raises:
            NotConnectedError: If not connected.
            TimeoutError: If the operation times out.
            OperationError: If the operation fails.
        """
        if handle.device_name not in self._connections:
            raise NotConnectedError(f"No session for {handle.device_name}")

        driver = self._connections[handle.device_name]
        source = kwargs.get("source")
        filter_type = kwargs.get("filter_type", "subtree")

        start_time = time.monotonic()
        try:
            if source:
                # get-config from specific datastore
                response = await driver.get_config(
                    source=source,
                    filter_=path,
                    filter_type=filter_type,
                )
            else:
                # get (operational + config data)
                response = await driver.get(filter_=path, filter_type=filter_type)

            elapsed_ms = (time.monotonic() - start_time) * 1000

            self._raise_if_failed(
                response,
                operation="GET",
                device_name=handle.device_name,
                error_cls=OperationError,
            )

            return CommandResult(
                output=response.result,
                elapsed_ms=elapsed_ms,
                cached=False,
            )
        except OperationError:
            raise
        except ScrapliTimeout as e:
            raise TimeoutError(f"GET timed out on {handle.device_name}: {e}") from e
        except Exception as e:
            raise OperationError(f"GET failed on {handle.device_name}: {e}") from e

    async def edit(
        self,
        handle: ConnectionHandle,
        config: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> CommandResult:
        """Perform a NETCONF edit-config operation.

        Args:
            handle: The connection handle.
            config: XML configuration payload to apply.
            **kwargs: Additional options:
                - target: Target datastore ("running" or "candidate").
                         Default: "running".

        Returns:
            CommandResult with operation result.

        Raises:
            NotConnectedError: If not connected.
            ConfigurationError: If the edit-config operation fails.
            TimeoutError: If the operation times out.
        """
        if handle.device_name not in self._connections:
            raise NotConnectedError(f"No session for {handle.device_name}")

        driver = self._connections[handle.device_name]
        target = kwargs.get("target", "running")

        start_time = time.monotonic()
        try:
            response = await driver.edit_config(config=config, target=target)
            elapsed_ms = (time.monotonic() - start_time) * 1000

            self._raise_if_failed(
                response,
                operation="edit-config",
                device_name=handle.device_name,
                error_cls=ConfigurationError,
            )

            return CommandResult(
                output=response.result,
                elapsed_ms=elapsed_ms,
                cached=False,
            )
        except ConfigurationError:
            raise
        except ScrapliTimeout as e:
            raise TimeoutError(
                f"edit-config timed out on {handle.device_name}: {e}"
            ) from e
        except Exception as e:
            raise ConfigurationError(
                f"edit-config failed on {handle.device_name}: {e}"
            ) from e

    async def lock(
        self,
        handle: ConnectionHandle,
        target: str = "running",
    ) -> CommandResult:
        """Lock a configuration datastore.

        Args:
            handle: The connection handle.
            target: Target datastore to lock ("running" or "candidate").

        Returns:
            CommandResult with lock result.

        Raises:
            NotConnectedError: If not connected.
            TimeoutError: If the lock operation times out.
            OperationError: If the lock operation fails.
        """
        if handle.device_name not in self._connections:
            raise NotConnectedError(f"No session for {handle.device_name}")

        driver = self._connections[handle.device_name]

        start_time = time.monotonic()
        try:
            response = await driver.lock(target=target)
            elapsed_ms = (time.monotonic() - start_time) * 1000

            self._raise_if_failed(
                response,
                operation="lock",
                device_name=handle.device_name,
                error_cls=OperationError,
            )

            return CommandResult(
                output=response.result,
                elapsed_ms=elapsed_ms,
                cached=False,
            )
        except OperationError:
            raise
        except ScrapliTimeout as e:
            raise TimeoutError(f"lock timed out on {handle.device_name}: {e}") from e
        except Exception as e:
            raise OperationError(f"lock failed on {handle.device_name}: {e}") from e

    async def unlock(
        self,
        handle: ConnectionHandle,
        target: str = "running",
    ) -> CommandResult:
        """Unlock a configuration datastore.

        Args:
            handle: The connection handle.
            target: Target datastore to unlock ("running" or "candidate").

        Returns:
            CommandResult with unlock result.

        Raises:
            NotConnectedError: If not connected.
            TimeoutError: If the unlock operation times out.
            OperationError: If the unlock operation fails.
        """
        if handle.device_name not in self._connections:
            raise NotConnectedError(f"No session for {handle.device_name}")

        driver = self._connections[handle.device_name]

        start_time = time.monotonic()
        try:
            response = await driver.unlock(target=target)
            elapsed_ms = (time.monotonic() - start_time) * 1000

            self._raise_if_failed(
                response,
                operation="unlock",
                device_name=handle.device_name,
                error_cls=OperationError,
            )

            return CommandResult(
                output=response.result,
                elapsed_ms=elapsed_ms,
                cached=False,
            )
        except OperationError:
            raise
        except ScrapliTimeout as e:
            raise TimeoutError(f"unlock timed out on {handle.device_name}: {e}") from e
        except Exception as e:
            raise OperationError(f"unlock failed on {handle.device_name}: {e}") from e

    async def commit(self, handle: ConnectionHandle) -> CommandResult:
        """Commit candidate configuration to running.

        Args:
            handle: The connection handle.

        Returns:
            CommandResult with commit result.

        Raises:
            NotConnectedError: If not connected.
            TimeoutError: If the commit times out.
            ConfigurationError: If the commit fails.
        """
        if handle.device_name not in self._connections:
            raise NotConnectedError(f"No session for {handle.device_name}")

        driver = self._connections[handle.device_name]

        start_time = time.monotonic()
        try:
            response = await driver.commit()
            elapsed_ms = (time.monotonic() - start_time) * 1000

            self._raise_if_failed(
                response,
                operation="commit",
                device_name=handle.device_name,
                error_cls=ConfigurationError,
            )

            return CommandResult(
                output=response.result,
                elapsed_ms=elapsed_ms,
                cached=False,
            )
        except ConfigurationError:
            raise
        except ScrapliTimeout as e:
            raise TimeoutError(f"commit timed out on {handle.device_name}: {e}") from e
        except Exception as e:
            raise ConfigurationError(
                f"commit failed on {handle.device_name}: {e}"
            ) from e

    async def discard_changes(self, handle: ConnectionHandle) -> CommandResult:
        """Discard candidate configuration changes.

        Args:
            handle: The connection handle.

        Returns:
            CommandResult with discard result.

        Raises:
            NotConnectedError: If not connected.
            TimeoutError: If the discard times out.
            OperationError: If the discard fails.
        """
        if handle.device_name not in self._connections:
            raise NotConnectedError(f"No session for {handle.device_name}")

        driver = self._connections[handle.device_name]

        start_time = time.monotonic()
        try:
            response = await driver.discard()
            elapsed_ms = (time.monotonic() - start_time) * 1000

            self._raise_if_failed(
                response,
                operation="discard",
                device_name=handle.device_name,
                error_cls=OperationError,
            )

            return CommandResult(
                output=response.result,
                elapsed_ms=elapsed_ms,
                cached=False,
            )
        except OperationError:
            raise
        except ScrapliTimeout as e:
            raise TimeoutError(f"discard timed out on {handle.device_name}: {e}") from e
        except Exception as e:
            raise OperationError(f"discard failed on {handle.device_name}: {e}") from e
