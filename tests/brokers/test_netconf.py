"""Tests for NETCONFBroker implementation."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from scrapli.exceptions import (
    ScrapliAuthenticationFailed,
    ScrapliConnectionError,
    ScrapliConnectionNotOpened,
    ScrapliTimeout,
)
from scrapli_netconf import AsyncNetconfDriver
from scrapli_netconf.constants import NetconfVersion
from scrapli_netconf.response import NetconfResponse

from huginn.brokers import (
    AuthenticationError,
    CapabilityError,
    ConfigurationError,
    ConnectionConfig,
    ConnectionError,
    ConnectionHandle,
    ConnectionState,
    InvalidHandleError,
    NETCONFBroker,
    NotConnectedError,
    OperationError,
    TimeoutError,
)


@pytest.fixture
def broker() -> NETCONFBroker:
    """Create a NETCONFBroker instance for testing."""
    return NETCONFBroker(broker_id="test-broker")


@pytest.fixture
def connection_config() -> ConnectionConfig:
    """Create a ConnectionConfig for testing."""
    return ConnectionConfig(
        device_name="router1",
        host="192.168.1.1",
        port=830,
        os="iosxe",
        credentials={"username": "admin", "password": "secret"},
        options={},
    )


@pytest.fixture
def connection_handle() -> ConnectionHandle:
    """Create a ConnectionHandle for testing."""
    return ConnectionHandle(
        broker_id="test-broker",
        device_name="router1",
        connection_type="netconf",
        state=ConnectionState.CONNECTED,
        metadata={"host": "192.168.1.1", "port": 830},
    )


class TestNETCONFBrokerProperties:
    """Tests for NETCONFBroker properties."""

    def test_name(self, broker: NETCONFBroker) -> None:
        """Test broker name property."""
        assert broker.name == "netconf"

    def test_connection_type(self, broker: NETCONFBroker) -> None:
        """Test broker connection_type property."""
        assert broker.connection_type == "netconf"

    def test_capabilities(self, broker: NETCONFBroker) -> None:
        """Test broker capabilities."""
        capabilities = broker.capabilities()
        assert capabilities == {"get", "edit"}

    def test_protocol_version(self, broker: NETCONFBroker) -> None:
        """Test PROTOCOL_VERSION attribute."""
        assert broker.PROTOCOL_VERSION == 1
        assert NETCONFBroker.PROTOCOL_VERSION == 1


class TestCacheKey:
    """Tests for cache_key method."""

    def test_cache_key_get_with_filter(self, broker: NETCONFBroker) -> None:
        """Test cache_key returns filter for GET operations."""
        key = broker.cache_key("get", filter="<interfaces/>")
        assert key == "<interfaces/>"

    def test_cache_key_get_with_path(self, broker: NETCONFBroker) -> None:
        """Test cache_key returns path for GET operations."""
        key = broker.cache_key("get", path="/interfaces")
        assert key == "/interfaces"

    def test_cache_key_edit(self, broker: NETCONFBroker) -> None:
        """Test cache_key returns None for edit operations."""
        key = broker.cache_key("edit", config="<config>...</config>")
        assert key is None

    def test_cache_key_unknown_operation(self, broker: NETCONFBroker) -> None:
        """Test cache_key returns None for unknown operations."""
        key = broker.cache_key("unknown")
        assert key is None


class TestOSValidation:
    """Tests for NETCONF OS validation."""

    @pytest.mark.parametrize("os", ["ios", "iosxe", "iosxr", "junos", "nxos"])
    def test_supported_os_accepted(self, broker: NETCONFBroker, os: str) -> None:
        """Test that each documented OS passes validation."""
        broker._validate_os(os)

    def test_missing_os_raises_error(self, broker: NETCONFBroker) -> None:
        """Test that None OS raises ConnectionError."""
        with pytest.raises(ConnectionError) as exc_info:
            broker._validate_os(None)
        assert "OS must be specified" in str(exc_info.value)

    def test_unsupported_os_raises_error(self, broker: NETCONFBroker) -> None:
        """Test that unsupported OS raises ConnectionError."""
        with pytest.raises(ConnectionError) as exc_info:
            broker._validate_os("eos")
        assert str(exc_info.value) == (
            "Unsupported OS 'eos'. Supported: ios, iosxe, iosxr, junos, nxos"
        )


class TestConnect:
    """Tests for connect method."""

    @pytest.mark.asyncio
    async def test_connect_success(
        self, broker: NETCONFBroker, connection_config: ConnectionConfig
    ) -> None:
        """Test successful connection."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = ["urn:ietf:params:netconf:base:1.1"]
            mock_driver_class.return_value = mock_driver

            handle = await broker.connect(connection_config)

            mock_driver.open.assert_awaited_once()
            assert handle.broker_id == "test-broker"
            assert handle.device_name == "router1"
            assert handle.connection_type == "netconf"
            assert handle.state == ConnectionState.CONNECTED

    @pytest.mark.asyncio
    async def test_connect_kwargs_accepted_by_real_driver(
        self, broker: NETCONFBroker, connection_config: ConnectionConfig
    ) -> None:
        """Test the real AsyncNetconfDriver accepts the broker's kwargs.

        Only open() is patched, so the real constructor runs and any drift
        between the broker's kwargs and scrapli_netconf's signature fails here.
        """
        with patch.object(AsyncNetconfDriver, "open", new_callable=AsyncMock):
            handle = await broker.connect(connection_config)

        driver = broker._connections[handle.device_name]
        assert isinstance(driver, AsyncNetconfDriver)
        assert driver.host == "192.168.1.1"
        assert driver.port == 830

    @pytest.mark.asyncio
    async def test_connect_default_port(self, broker: NETCONFBroker) -> None:
        """Test connection uses port 830 by default when port 22 is specified."""
        config = ConnectionConfig(
            device_name="router1",
            host="192.168.1.1",
            port=22,  # SSH default, should be converted to 830
            os="iosxe",
            credentials={"username": "admin", "password": "secret"},
        )
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver_class.return_value = mock_driver

            handle = await broker.connect(config)

            call_kwargs = mock_driver_class.call_args.kwargs
            assert call_kwargs["port"] == 830
            assert handle.metadata["port"] == 830

    @pytest.mark.asyncio
    async def test_connect_auth_failure(
        self, broker: NETCONFBroker, connection_config: ConnectionConfig
    ) -> None:
        """Test connection with authentication failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.open.side_effect = ScrapliAuthenticationFailed("Auth failed")
            mock_driver_class.return_value = mock_driver

            with pytest.raises(AuthenticationError) as exc_info:
                await broker.connect(connection_config)

            assert "Authentication failed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_connect_connection_failure(
        self, broker: NETCONFBroker, connection_config: ConnectionConfig
    ) -> None:
        """Test connection failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.open.side_effect = ScrapliConnectionError("Connection refused")
            mock_driver_class.return_value = mock_driver

            with pytest.raises(ConnectionError) as exc_info:
                await broker.connect(connection_config)

            assert "Connection failed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_connect_timeout(
        self, broker: NETCONFBroker, connection_config: ConnectionConfig
    ) -> None:
        """Test connection timeout."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.open.side_effect = ScrapliTimeout("Timed out")
            mock_driver_class.return_value = mock_driver

            with pytest.raises(TimeoutError) as exc_info:
                await broker.connect(connection_config)

            assert "timed out" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_connect_failed_open_force_closes_transport_and_channel(
        self, broker: NETCONFBroker, connection_config: ConnectionConfig
    ) -> None:
        """Failed driver.open() closes partially opened transport and channel."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.transport = MagicMock()
            mock_driver.channel = MagicMock()
            mock_driver.open.side_effect = ScrapliConnectionError("hello failed")
            mock_driver_class.return_value = mock_driver

            with pytest.raises(ConnectionError):
                await broker.connect(connection_config)

            mock_driver.transport.close.assert_called_once()
            mock_driver.channel.close.assert_called_once()
            assert connection_config.device_name not in broker._connections

    @pytest.mark.asyncio
    async def test_connect_cancelled_open_force_closes_and_reraises(
        self, broker: NETCONFBroker, connection_config: ConnectionConfig
    ) -> None:
        """CancelledError during open() closes transport/channel and propagates."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.transport = MagicMock()
            mock_driver.channel = MagicMock()
            mock_driver.open.side_effect = asyncio.CancelledError()
            mock_driver_class.return_value = mock_driver

            with pytest.raises(asyncio.CancelledError):
                await broker.connect(connection_config)

            mock_driver.transport.close.assert_called_once()
            mock_driver.channel.close.assert_called_once()
            assert connection_config.device_name not in broker._connections

    @pytest.mark.asyncio
    async def test_connect_repeat_closes_previous_driver(
        self, broker: NETCONFBroker, connection_config: ConnectionConfig
    ) -> None:
        """Calling connect() twice for the same device closes the prior driver."""
        first_driver = AsyncMock()
        first_driver.server_capabilities = []
        first_driver.transport = MagicMock()
        first_driver.channel = MagicMock()
        second_driver = AsyncMock()
        second_driver.server_capabilities = []
        second_driver.transport = MagicMock()
        second_driver.channel = MagicMock()

        with patch(
            "huginn.brokers.netconf.AsyncNetconfDriver",
            side_effect=[first_driver, second_driver],
        ):
            await broker.connect(connection_config)
            await broker.connect(connection_config)

        first_driver.close.assert_awaited_once()
        first_driver.transport.close.assert_called_once()
        first_driver.channel.close.assert_called_once()
        assert broker._connections[connection_config.device_name] is second_driver


class TestDisconnect:
    """Tests for disconnect method."""

    @pytest.mark.asyncio
    async def test_disconnect(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test successful disconnect."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            await broker.disconnect(connection_handle)

            mock_driver.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_disconnect_invalid_handle(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test disconnect with invalid handle."""
        with pytest.raises(InvalidHandleError):
            await broker.disconnect(connection_handle)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            ScrapliConnectionNotOpened("not open"),
            ScrapliConnectionError("connection lost"),
            ScrapliTimeout("close timed out"),
            BrokenPipeError("closed"),
        ],
    )
    async def test_disconnect_tolerates_close_errors_and_force_closes(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        error: Exception,
    ) -> None:
        """Disconnect logs a warning and still force-closes transport and channel."""
        monkeypatch.setattr(logging.getLogger("huginn"), "propagate", True)
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.transport = MagicMock()
            mock_driver.channel = MagicMock()
            mock_driver.close.side_effect = error
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            await broker.disconnect(connection_handle)

            mock_driver.transport.close.assert_called_once()
            mock_driver.channel.close.assert_called_once()
            assert connection_handle.device_name not in broker._connections
            assert any(
                record.levelno == logging.WARNING
                and connection_handle.device_name in record.message
                for record in caplog.records
            )


class TestIsAlive:
    """Tests for is_alive method."""

    @pytest.mark.asyncio
    async def test_is_alive_true(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test is_alive returns True for active connection."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.isalive = MagicMock(return_value=True)
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            result = await broker.is_alive(connection_handle)

            assert result is True

    @pytest.mark.asyncio
    async def test_is_alive_false(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test is_alive returns False for dead connection."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.isalive = MagicMock(return_value=False)
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            result = await broker.is_alive(connection_handle)

            assert result is False

    @pytest.mark.asyncio
    async def test_is_alive_no_connection(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test is_alive returns False for non-existent connection."""
        result = await broker.is_alive(connection_handle)
        assert result is False


class TestReconnect:
    """Tests for reconnect method."""

    @pytest.mark.asyncio
    async def test_reconnect_success(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test successful reconnect."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            new_handle = await broker.reconnect(connection_handle)

            assert new_handle.device_name == connection_handle.device_name
            assert new_handle.state == ConnectionState.CONNECTED

    @pytest.mark.asyncio
    async def test_reconnect_invalid_handle(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test reconnect with no stored config."""
        with pytest.raises(InvalidHandleError):
            await broker.reconnect(connection_handle)


class TestExecute:
    """Tests for execute method (raw RPC)."""

    @pytest.mark.asyncio
    async def test_execute_rpc_success(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test successful RPC execution."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply>...</rpc-reply>"
            mock_response.failed = False
            mock_driver.rpc.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            result = await broker.execute(connection_handle, "<get-schema/>")

            assert result.output == "<rpc-reply>...</rpc-reply>"
            assert result.cached is False

    @pytest.mark.asyncio
    async def test_execute_not_connected(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test execute when not connected."""
        with pytest.raises(NotConnectedError):
            await broker.execute(connection_handle, "<get-schema/>")

    @pytest.mark.asyncio
    async def test_execute_timeout(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test execute timeout."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.rpc.side_effect = ScrapliTimeout("RPC timed out")
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(TimeoutError):
                await broker.execute(connection_handle, "<get-schema/>")

    @pytest.mark.asyncio
    async def test_execute_rpc_error_raises_operation_error(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test execute raises OperationError when response indicates RPC failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = (
                "<rpc-reply><rpc-error>"
                "<error-message>Unknown schema</error-message>"
                "</rpc-error></rpc-reply>"
            )
            mock_response.failed = True
            mock_response.error_messages = ["Unknown schema"]
            mock_driver.rpc.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(OperationError) as exc_info:
                await broker.execute(connection_handle, "<get-schema/>")

            assert str(exc_info.value) == "RPC failed on router1: Unknown schema"

    @pytest.mark.asyncio
    async def test_execute_rpc_error_falls_back_to_result(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test execute falls back to response.result when error_messages is empty."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = (
                "<rpc-reply><rpc-error>"
                "<error-tag>operation-failed</error-tag>"
                "</rpc-error></rpc-reply>"
            )
            mock_response.failed = True
            mock_response.error_messages = []
            mock_driver.rpc.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(OperationError) as exc_info:
                await broker.execute(connection_handle, "<get-schema/>")

            assert "RPC failed on router1:" in str(exc_info.value)
            assert "<error-tag>operation-failed</error-tag>" in str(exc_info.value)


class TestConfigure:
    """Tests for configure method (unsupported)."""

    @pytest.mark.asyncio
    async def test_configure_raises_capability_error(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test that configure raises CapabilityError."""
        with pytest.raises(CapabilityError) as exc_info:
            await broker.configure(connection_handle, ["command1", "command2"])

        assert "configure" in str(exc_info.value).lower()


class TestGet:
    """Tests for GET operations."""

    @pytest.mark.asyncio
    async def test_get_success(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test successful GET request."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<data><interfaces/></data>"
            mock_response.failed = False
            mock_driver.get.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            result = await broker.get(connection_handle, "<interfaces/>")

            mock_driver.get.assert_called_once()
            assert result.output == "<data><interfaces/></data>"
            assert result.cached is False

    @pytest.mark.asyncio
    async def test_get_config_from_source(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test get-config from specific datastore."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<data><config/></data>"
            mock_response.failed = False
            mock_driver.get_config.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            result = await broker.get(
                connection_handle, "<interfaces/>", source="running"
            )

            mock_driver.get_config.assert_called_once_with(
                source="running",
                filter_="<interfaces/>",
                filter_type="subtree",
            )
            assert result.output == "<data><config/></data>"

    @pytest.mark.asyncio
    async def test_get_not_connected(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test GET when not connected."""
        with pytest.raises(NotConnectedError):
            await broker.get(connection_handle, "<interfaces/>")

    @pytest.mark.asyncio
    async def test_get_timeout(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test GET timeout."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.get.side_effect = ScrapliTimeout("GET timed out")
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(TimeoutError):
                await broker.get(connection_handle, "<interfaces/>")

    @pytest.mark.asyncio
    async def test_get_rpc_error_raises_operation_error(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test GET raises OperationError when response indicates RPC failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><rpc-error/></rpc-reply>"
            mock_response.failed = True
            mock_response.error_messages = ["Access denied"]
            mock_driver.get.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(OperationError) as exc_info:
                await broker.get(connection_handle, "<interfaces/>")

            assert str(exc_info.value) == "GET failed on router1: Access denied"

    @pytest.mark.asyncio
    async def test_get_config_rpc_error_raises_operation_error(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test get-config raises OperationError when response indicates RPC failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><rpc-error/></rpc-reply>"
            mock_response.failed = True
            mock_response.error_messages = ["Unknown datastore"]
            mock_driver.get_config.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(OperationError) as exc_info:
                await broker.get(connection_handle, "<interfaces/>", source="candidate")

            assert str(exc_info.value) == "GET failed on router1: Unknown datastore"

    @pytest.mark.asyncio
    async def test_get_real_netconf_response_rpc_error(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test real NetconfResponse with rpc-error raises OperationError."""
        real_response = NetconfResponse(
            netconf_version=NetconfVersion.VERSION_1_0,
            xml_input=MagicMock(),
            host="192.168.1.1",
            channel_input="<get/>",
        )
        real_response.record_response(
            b"<rpc-reply><rpc-error>"
            b"<error-type>protocol</error-type>"
            b"<error-tag>access-denied</error-tag>"
            b"<error-message>Authorization failed</error-message>"
            b"</rpc-error></rpc-reply>]]>]]>"
        )

        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.get.return_value = real_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(OperationError) as exc_info:
                await broker.get(connection_handle, "<interfaces/>")

            assert str(exc_info.value) == "GET failed on router1: Authorization failed"


class TestEdit:
    """Tests for edit-config operations."""

    @pytest.mark.asyncio
    async def test_edit_success(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test successful edit-config."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><ok/></rpc-reply>"
            mock_response.failed = False
            mock_driver.edit_config.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            result = await broker.edit(
                connection_handle,
                "<config><interfaces/></config>",
            )

            mock_driver.edit_config.assert_called_once_with(
                config="<config><interfaces/></config>",
                target="running",
            )
            assert result.output == "<rpc-reply><ok/></rpc-reply>"

    @pytest.mark.asyncio
    async def test_edit_to_candidate(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test edit-config to candidate datastore."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><ok/></rpc-reply>"
            mock_response.failed = False
            mock_driver.edit_config.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            await broker.edit(
                connection_handle,
                "<config><interfaces/></config>",
                target="candidate",
            )

            mock_driver.edit_config.assert_called_once_with(
                config="<config><interfaces/></config>",
                target="candidate",
            )

    @pytest.mark.asyncio
    async def test_edit_failure(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test edit-config failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-error>Invalid config</rpc-error>"
            mock_response.failed = True
            mock_driver.edit_config.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(ConfigurationError) as exc_info:
                await broker.edit(
                    connection_handle,
                    "<config><invalid/></config>",
                )

            assert "edit-config failed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_edit_failure_uses_error_messages(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test edit-config failure includes parsed rpc-error messages."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><rpc-error/></rpc-reply>"
            mock_response.failed = True
            mock_response.error_messages = ["Invalid leaf value", "Missing element"]
            mock_driver.edit_config.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(ConfigurationError) as exc_info:
                await broker.edit(
                    connection_handle,
                    "<config><invalid/></config>",
                )

            assert (
                str(exc_info.value)
                == "edit-config failed on router1: Invalid leaf value; Missing element"
            )

    @pytest.mark.asyncio
    async def test_edit_not_connected(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test edit when not connected."""
        with pytest.raises(NotConnectedError):
            await broker.edit(connection_handle, "<config/>")

    @pytest.mark.asyncio
    async def test_edit_timeout(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test edit timeout."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.edit_config.side_effect = ScrapliTimeout("Timed out")
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(TimeoutError):
                await broker.edit(connection_handle, "<config/>")


class TestLockUnlock:
    """Tests for lock/unlock operations."""

    @pytest.mark.asyncio
    async def test_lock_success(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test successful lock."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><ok/></rpc-reply>"
            mock_response.failed = False
            mock_driver.lock.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            result = await broker.lock(connection_handle, "running")

            mock_driver.lock.assert_called_once_with(target="running")
            assert result.output == "<rpc-reply><ok/></rpc-reply>"

    @pytest.mark.asyncio
    async def test_lock_not_connected(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test lock when not connected."""
        with pytest.raises(NotConnectedError):
            await broker.lock(connection_handle)

    @pytest.mark.asyncio
    async def test_lock_rpc_error_raises_operation_error(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test lock raises OperationError when response indicates RPC failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><rpc-error/></rpc-reply>"
            mock_response.failed = True
            mock_response.error_messages = ["Lock is already held"]
            mock_driver.lock.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(OperationError) as exc_info:
                await broker.lock(connection_handle, "running")

            assert str(exc_info.value) == "lock failed on router1: Lock is already held"

    @pytest.mark.asyncio
    async def test_lock_timeout(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test lock timeout raises TimeoutError."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.lock.side_effect = ScrapliTimeout("Lock timed out")
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(TimeoutError) as exc_info:
                await broker.lock(connection_handle, "running")

            assert "lock timed out on router1" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_unlock_success(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test successful unlock."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><ok/></rpc-reply>"
            mock_response.failed = False
            mock_driver.unlock.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            result = await broker.unlock(connection_handle, "candidate")

            mock_driver.unlock.assert_called_once_with(target="candidate")
            assert result.output == "<rpc-reply><ok/></rpc-reply>"

    @pytest.mark.asyncio
    async def test_unlock_not_connected(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test unlock when not connected."""
        with pytest.raises(NotConnectedError):
            await broker.unlock(connection_handle)

    @pytest.mark.asyncio
    async def test_unlock_rpc_error_raises_operation_error(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test unlock raises OperationError when response indicates RPC failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><rpc-error/></rpc-reply>"
            mock_response.failed = True
            mock_response.error_messages = ["Not locked by this session"]
            mock_driver.unlock.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(OperationError) as exc_info:
                await broker.unlock(connection_handle, "candidate")

            assert (
                str(exc_info.value)
                == "unlock failed on router1: Not locked by this session"
            )

    @pytest.mark.asyncio
    async def test_unlock_timeout(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test unlock timeout raises TimeoutError."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.unlock.side_effect = ScrapliTimeout("Unlock timed out")
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(TimeoutError) as exc_info:
                await broker.unlock(connection_handle, "candidate")

            assert "unlock timed out on router1" in str(exc_info.value)


class TestCommitDiscard:
    """Tests for commit/discard operations."""

    @pytest.mark.asyncio
    async def test_commit_success(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test successful commit."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><ok/></rpc-reply>"
            mock_response.failed = False
            mock_driver.commit.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            result = await broker.commit(connection_handle)

            mock_driver.commit.assert_called_once()
            assert result.output == "<rpc-reply><ok/></rpc-reply>"

    @pytest.mark.asyncio
    async def test_commit_not_connected(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test commit when not connected."""
        with pytest.raises(NotConnectedError):
            await broker.commit(connection_handle)

    @pytest.mark.asyncio
    async def test_commit_failure(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test commit failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.commit.side_effect = Exception("Commit failed")
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(ConfigurationError) as exc_info:
                await broker.commit(connection_handle)

            assert "commit failed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_commit_rpc_error_raises_configuration_error(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test commit raises ConfigurationError when response indicates RPC failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><rpc-error/></rpc-reply>"
            mock_response.failed = True
            mock_response.error_messages = ["Candidate validation failed"]
            mock_driver.commit.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(ConfigurationError) as exc_info:
                await broker.commit(connection_handle)

            assert (
                str(exc_info.value)
                == "commit failed on router1: Candidate validation failed"
            )

    @pytest.mark.asyncio
    async def test_commit_timeout(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test commit timeout raises TimeoutError."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.commit.side_effect = ScrapliTimeout("Commit timed out")
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(TimeoutError) as exc_info:
                await broker.commit(connection_handle)

            assert "commit timed out on router1" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_discard_success(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test successful discard."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><ok/></rpc-reply>"
            mock_response.failed = False
            mock_driver.discard.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)
            result = await broker.discard_changes(connection_handle)

            mock_driver.discard.assert_called_once()
            assert result.output == "<rpc-reply><ok/></rpc-reply>"

    @pytest.mark.asyncio
    async def test_discard_not_connected(
        self, broker: NETCONFBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Test discard when not connected."""
        with pytest.raises(NotConnectedError):
            await broker.discard_changes(connection_handle)

    @pytest.mark.asyncio
    async def test_discard_rpc_error_raises_operation_error(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test discard raises OperationError when response indicates RPC failure."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_response = MagicMock()
            mock_response.result = "<rpc-reply><rpc-error/></rpc-reply>"
            mock_response.failed = True
            mock_response.error_messages = ["Candidate datastore locked"]
            mock_driver.discard.return_value = mock_response
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(OperationError) as exc_info:
                await broker.discard_changes(connection_handle)

            assert (
                str(exc_info.value)
                == "discard failed on router1: Candidate datastore locked"
            )

    @pytest.mark.asyncio
    async def test_discard_timeout(
        self,
        broker: NETCONFBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Test discard timeout raises TimeoutError."""
        with patch("huginn.brokers.netconf.AsyncNetconfDriver") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver.server_capabilities = []
            mock_driver.discard.side_effect = ScrapliTimeout("Discard timed out")
            mock_driver_class.return_value = mock_driver

            await broker.connect(connection_config)

            with pytest.raises(TimeoutError) as exc_info:
                await broker.discard_changes(connection_handle)

            assert "discard timed out on router1" in str(exc_info.value)


class TestProtocolCompliance:
    """Tests for protocol compliance."""

    def test_netconf_broker_is_protocol_compliant(self) -> None:
        """Test that NETCONFBroker implements the protocol."""
        from huginn.brokers import ConnectionBrokerProtocolV1

        broker = NETCONFBroker()
        assert isinstance(broker, ConnectionBrokerProtocolV1)
