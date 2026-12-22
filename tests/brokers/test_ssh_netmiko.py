"""Tests for SSHBroker's Netmiko backend (ssh_transport: netmiko)."""

import logging
import re
from unittest.mock import MagicMock, patch

import pytest
from netmiko.base_connection import BaseConnection
from netmiko.channel import SSHChannel
from paramiko import Channel

from huginn.brokers import (
    AuthenticationError,
    CommandError,
    ConfigurationError,
    ConnectionConfig,
    ConnectionError,
    ConnectionHandle,
    ConnectionState,
    InvalidHandleError,
    NotConnectedError,
    SSHBroker,
    TimeoutError,
)


@pytest.fixture
def broker() -> SSHBroker:
    """Create an SSHBroker instance for testing."""
    return SSHBroker(broker_id="test-broker")


@pytest.fixture
def connection_config() -> ConnectionConfig:
    """Create a ConnectionConfig requesting Netmiko."""
    return ConnectionConfig(
        device_name="router1",
        host="192.168.1.1",
        port=22,
        os="nxos",
        credentials={"username": "admin", "password": "secret"},
        options={"ssh_transport": "netmiko"},
    )


@pytest.fixture
def connection_handle() -> ConnectionHandle:
    """Create a ConnectionHandle for testing."""
    return ConnectionHandle(
        broker_id="test-broker",
        device_name="router1",
        connection_type="ssh",
        state=ConnectionState.CONNECTED,
        metadata={"host": "192.168.1.1", "port": 22, "backend": "netmiko"},
    )


def _netmiko_config(
    os: str | None = "nxos",
    options: dict | None = None,
    credentials: dict | None = None,
) -> ConnectionConfig:
    """Helper to build a config with ssh_transport: netmiko."""
    opts = {"ssh_transport": "netmiko", **(options or {})}
    return ConnectionConfig(
        device_name="router1",
        host="192.0.2.10",
        port=22,
        os=os,
        credentials=credentials or {"username": "admin", "password": "secret"},
        options=opts,
    )


class TestNetmikoTransportSelection:
    """Backend selection via ssh_transport option."""

    @pytest.mark.asyncio
    async def test_explicit_netmiko_uses_netmiko_backend(
        self, broker: SSHBroker
    ) -> None:
        """ssh_transport: netmiko selects Netmiko even on non-Windows."""
        config = _netmiko_config()
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_connect.return_value = mock_conn

            handle = await broker.connect(config)

            mock_connect.assert_called_once()
            assert handle.metadata["backend"] == "netmiko"
            assert broker._backends["router1"] == "netmiko"

    @pytest.mark.asyncio
    async def test_explicit_scrapli_uses_scrapli_backend(
        self, broker: SSHBroker
    ) -> None:
        """ssh_transport: scrapli selects Scrapli even with Netmiko available."""
        from unittest.mock import AsyncMock

        config = ConnectionConfig(
            device_name="router1",
            host="192.0.2.10",
            port=22,
            os="nxos",
            credentials={"username": "admin", "password": "secret"},
            options={"ssh_transport": "scrapli"},
        )
        with patch("huginn.brokers.ssh.AsyncScrapli") as mock_driver_class:
            mock_driver = AsyncMock()
            mock_driver_class.return_value = mock_driver

            handle = await broker.connect(config)

            mock_driver_class.assert_called_once()
            assert handle.metadata["backend"] == "scrapli"

    @pytest.mark.asyncio
    async def test_auto_on_non_windows_prefers_scrapli(self, broker: SSHBroker) -> None:
        """Auto (default) on Linux/macOS prefers Scrapli when available."""
        from unittest.mock import AsyncMock

        # No ssh_transport key -> auto
        config = ConnectionConfig(
            device_name="router1",
            host="192.0.2.10",
            port=22,
            os="nxos",
            credentials={"username": "admin", "password": "secret"},
            options={},
        )
        # Pretend we are on Linux
        with patch("huginn.brokers.ssh.sys") as mock_sys:
            mock_sys.platform = "linux"
            with patch("huginn.brokers.ssh.AsyncScrapli") as mock_driver_class:
                mock_driver = AsyncMock()
                mock_driver_class.return_value = mock_driver

                handle = await broker.connect(config)

                mock_driver_class.assert_called_once()
                assert handle.metadata["backend"] == "scrapli"

    @pytest.mark.asyncio
    async def test_auto_on_windows_prefers_netmiko(self, broker: SSHBroker) -> None:
        """Auto on Windows prefers Netmiko when available."""
        config = ConnectionConfig(
            device_name="router1",
            host="192.0.2.10",
            port=22,
            os="nxos",
            credentials={"username": "admin", "password": "secret"},
            options={},
        )
        with patch("huginn.brokers.ssh.sys") as mock_sys:
            mock_sys.platform = "win32"
            with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
                mock_conn = MagicMock()
                mock_connect.return_value = mock_conn

                handle = await broker.connect(config)

                mock_connect.assert_called_once()
                assert mock_connect.call_args.kwargs["ssh_strict"] is True
                assert mock_connect.call_args.kwargs["system_host_keys"] is True
                assert handle.metadata["backend"] == "netmiko"

    def test_invalid_ssh_transport_raises(self, broker: SSHBroker) -> None:
        """Invalid ssh_transport value raises ConnectionError."""
        with pytest.raises(ConnectionError, match="ssh_transport"):
            broker._select_backend({"ssh_transport": "bogus"})

    def test_valid_ssh_transport_values(self, broker: SSHBroker) -> None:
        """All documented values are accepted (when backends available)."""
        # scrapli should be available in test env
        assert broker._select_backend({"ssh_transport": "scrapli"}) == "scrapli"
        assert broker._select_backend({"ssh_transport": "netmiko"}) == "netmiko"
        assert broker._select_backend({"ssh_transport": "auto"}) == "scrapli"
        assert broker._select_backend({}) == "scrapli"


class TestNetmikoPlatformMapping:
    """OS mapping for Netmiko path."""

    @pytest.mark.asyncio
    async def test_aci_uses_cisco_nxos(self, broker: SSHBroker) -> None:
        """os: aci maps to cisco_nxos for Netmiko too."""
        config = _netmiko_config(os="aci")
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_connect.return_value = mock_conn

            handle = await broker.connect(config)

            call_kwargs = mock_connect.call_args.kwargs
            assert call_kwargs["device_type"] == "cisco_nxos"
            assert handle.state == ConnectionState.CONNECTED

    @pytest.mark.asyncio
    async def test_iosxr_uses_cisco_xr(self, broker: SSHBroker) -> None:
        """os: iosxr maps to cisco_xr (not cisco_iosxr)."""
        config = _netmiko_config(os="iosxr")
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_connect.return_value = mock_conn

            await broker.connect(config)

            assert mock_connect.call_args.kwargs["device_type"] == "cisco_xr"

    @pytest.mark.asyncio
    async def test_missing_os_raises(self, broker: SSHBroker) -> None:
        """Missing OS raises ConnectionError."""
        config = _netmiko_config(os=None)
        with pytest.raises(ConnectionError, match="OS must be specified"):
            await broker.connect(config)

    @pytest.mark.asyncio
    async def test_unsupported_os_raises(self, broker: SSHBroker) -> None:
        """Unsupported OS raises ConnectionError."""
        config = _netmiko_config(os="unsupported")
        with pytest.raises(ConnectionError, match="Unsupported OS"):
            await broker.connect(config)


class TestNetmikoConnect:
    """Connect via Netmiko."""

    @pytest.mark.asyncio
    async def test_connect_success(
        self, broker: SSHBroker, connection_config: ConnectionConfig
    ) -> None:
        """Successful Netmiko connection."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_connect.return_value = mock_conn

            handle = await broker.connect(connection_config)

            mock_connect.assert_called_once()
            call_kwargs = mock_connect.call_args.kwargs
            assert call_kwargs["host"] == "192.168.1.1"
            assert call_kwargs["port"] == 22
            assert call_kwargs["device_type"] == "cisco_nxos"
            assert call_kwargs["username"] == "admin"
            assert call_kwargs["password"] == "secret"
            assert handle.broker_id == "test-broker"
            assert handle.device_name == "router1"
            assert handle.state == ConnectionState.CONNECTED

    @pytest.mark.asyncio
    async def test_connect_passes_credentials_and_options(
        self, broker: SSHBroker
    ) -> None:
        """Credentials and options are translated correctly."""
        config = ConnectionConfig(
            device_name="router1",
            host="192.0.2.10",
            port=22,
            os="ios",
            credentials={
                "username": "admin",
                "password": "secret",
                "private_key": "/tmp/key",
            },
            options={"ssh_transport": "netmiko", "conn_timeout": 30},
        )
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_connect.return_value = mock_conn

            await broker.connect(config)

            call_kwargs = mock_connect.call_args.kwargs
            assert call_kwargs["key_file"] == "/tmp/key"
            assert call_kwargs["use_keys"] is True
            assert call_kwargs["conn_timeout"] == 30
            # ssh_transport itself is not passed through
            assert "ssh_transport" not in call_kwargs

    @pytest.mark.asyncio
    async def test_connect_auth_failure(
        self, broker: SSHBroker, connection_config: ConnectionConfig
    ) -> None:
        """Netmiko auth failure maps to AuthenticationError."""
        from netmiko.exceptions import NetmikoAuthenticationException

        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_connect.side_effect = NetmikoAuthenticationException("auth failed")

            with pytest.raises(AuthenticationError, match="Authentication failed"):
                await broker.connect(connection_config)

    @pytest.mark.asyncio
    async def test_connect_timeout(
        self, broker: SSHBroker, connection_config: ConnectionConfig
    ) -> None:
        """Netmiko timeout maps to TimeoutError."""
        from netmiko.exceptions import NetmikoTimeoutException

        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_connect.side_effect = NetmikoTimeoutException("timed out")

            with pytest.raises(TimeoutError, match="timed out"):
                await broker.connect(connection_config)

    @pytest.mark.asyncio
    async def test_connect_connection_failure(
        self, broker: SSHBroker, connection_config: ConnectionConfig
    ) -> None:
        """Netmiko connection failure maps to ConnectionError."""
        from netmiko.exceptions import ConnectionException

        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_connect.side_effect = ConnectionException("refused")

            with pytest.raises(ConnectionError, match="Connection failed"):
                await broker.connect(connection_config)

    @pytest.mark.asyncio
    async def test_connect_filters_scrapli_only_options(
        self, broker: SSHBroker
    ) -> None:
        """Scrapli-only options like transport_options are dropped."""
        config = ConnectionConfig(
            device_name="router1",
            host="192.0.2.10",
            port=22,
            os="nxos",
            credentials={"username": "admin", "password": "secret"},
            options={
                "ssh_transport": "netmiko",
                "transport_options": {"asyncssh": {"foo": "bar"}},
            },
        )
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_connect.return_value = mock_conn

            await broker.connect(config)

            assert "transport_options" not in mock_connect.call_args.kwargs

    @pytest.mark.asyncio
    async def test_connect_repeat_closes_previous_netmiko_connection(
        self, broker: SSHBroker, connection_config: ConnectionConfig
    ) -> None:
        """Calling connect() twice for the same device disconnects the prior session."""
        first_conn = MagicMock()
        second_conn = MagicMock()
        with patch(
            "huginn.brokers.ssh.ConnectHandler",
            side_effect=[first_conn, second_conn],
        ):
            await broker.connect(connection_config)
            await broker.connect(connection_config)

        first_conn.disconnect.assert_called_once()
        assert broker._connections[connection_config.device_name] is second_conn


class TestNetmikoDisconnect:
    """Disconnect via Netmiko."""

    @pytest.mark.asyncio
    async def test_disconnect(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Successful Netmiko disconnect."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            await broker.disconnect(connection_handle)

            mock_conn.disconnect.assert_called_once()
            assert "router1" not in broker._connections

    @pytest.mark.asyncio
    async def test_disconnect_warns_on_failure(
        self,
        broker: SSHBroker,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A broken Netmiko close logs a warning naming the device."""
        monkeypatch.setattr(logging.getLogger("huginn"), "propagate", True)
        with patch("huginn.brokers.ssh.ConnectHandler") as connect:
            connect.return_value.disconnect.side_effect = OSError("closed")
            handle = await broker.connect(_netmiko_config())
            await broker.disconnect(handle)

        assert any(
            record.levelno == logging.WARNING and handle.device_name in record.message
            for record in caplog.records
        )

    @pytest.mark.asyncio
    async def test_disconnect_invalid_handle(
        self, broker: SSHBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Disconnect with invalid handle raises."""
        with pytest.raises(InvalidHandleError):
            await broker.disconnect(connection_handle)


class TestNetmikoIsAlive:
    """is_alive via Netmiko."""

    @pytest.mark.asyncio
    async def test_probe_writes_nothing(self, broker: SSHBroker) -> None:
        """A NUL written by Netmiko's is_alive can become the IOS-XE prompt."""
        channel = MagicMock(spec=Channel, closed=False)
        channel.transport = MagicMock()
        channel.transport.is_active.return_value = True
        driver = BaseConnection(host="192.0.2.10", auto_connect=False)
        driver.remote_conn = channel
        driver.channel = SSHChannel(conn=channel, encoding=driver.encoding)
        with patch("huginn.brokers.ssh.ConnectHandler", return_value=driver):
            handle = await broker.connect(_netmiko_config())
            assert await broker.is_alive(handle) is True
            channel.sendall.assert_not_called()
            channel.send.assert_not_called()
            await broker.disconnect(handle)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", ["missing", "closed", "no_transport", "inactive"])
    async def test_is_alive_false(self, broker: SSHBroker, state: str) -> None:
        """A live session requires an open channel and an active transport."""
        with patch("huginn.brokers.ssh.ConnectHandler") as connect:
            driver = connect.return_value
            channel = driver.remote_conn
            channel.closed = state == "closed"
            channel.transport.is_active.return_value = state != "inactive"
            if state == "missing":
                driver.remote_conn = None
            elif state == "no_transport":
                channel.transport = None
            handle = await broker.connect(_netmiko_config())
            assert await broker.is_alive(handle) is False
            driver.is_alive.assert_not_called()

    @pytest.mark.asyncio
    async def test_is_alive_no_connection(
        self, broker: SSHBroker, connection_handle: ConnectionHandle
    ) -> None:
        """is_alive returns False when not connected."""
        result = await broker.is_alive(connection_handle)
        assert result is False


class TestNetmikoReconnect:
    """Reconnect via Netmiko."""

    @pytest.mark.asyncio
    async def test_reconnect_success(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Reconnect with Netmiko."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            mock_connect.reset_mock()

            new_handle = await broker.reconnect(connection_handle)

            # Disconnect + new connect
            mock_conn.disconnect.assert_called_once()
            mock_connect.assert_called_once()
            assert new_handle.device_name == connection_handle.device_name
            assert new_handle.state == ConnectionState.CONNECTED

    @pytest.mark.asyncio
    async def test_reconnect_invalid_handle(
        self, broker: SSHBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Reconnect without stored config raises."""
        with pytest.raises(InvalidHandleError):
            await broker.reconnect(connection_handle)


class TestNetmikoExecute:
    """Execute via Netmiko."""

    @pytest.mark.asyncio
    async def test_execute_success(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Successful execute via Netmiko."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.return_value = "Cisco IOS version 15.1"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            result = await broker.execute(connection_handle, "show version")

            mock_conn.send_command.assert_called_once_with("show version")
            assert result.output == "Cisco IOS version 15.1"
            assert result.cached is False
            assert result.elapsed_ms >= 0

    @pytest.mark.asyncio
    async def test_execute_not_connected(
        self, broker: SSHBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Execute without connection raises."""
        with pytest.raises(NotConnectedError):
            await broker.execute(connection_handle, "show version")

    @pytest.mark.asyncio
    async def test_execute_timeout(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Execute timeout via Netmiko raises TimeoutError."""
        from netmiko.exceptions import ReadTimeout

        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.side_effect = ReadTimeout("timed out")
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)

            with pytest.raises(TimeoutError):
                await broker.execute(connection_handle, "show version")

    @pytest.mark.asyncio
    async def test_execute_command_error(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Execute failure via Netmiko raises CommandError."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.side_effect = RuntimeError("cmd failed")
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)

            with pytest.raises(CommandError):
                await broker.execute(connection_handle, "show version")

    @pytest.mark.asyncio
    async def test_execute_translates_timeout_ops(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Scrapli's timeout_ops is translated to Netmiko's read_timeout."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.return_value = "ok"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            await broker.execute(connection_handle, "show version", timeout_ops=30)

            call_kwargs = mock_conn.send_command.call_args.kwargs
            assert call_kwargs["read_timeout"] == 30
            assert "timeout_ops" not in call_kwargs


class TestNetmikoConfigure:
    """Configure via Netmiko."""

    @pytest.mark.asyncio
    async def test_configure_success(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Successful configure via Netmiko."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_config_set.return_value = "config applied"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            result = await broker.configure(
                connection_handle,
                ["interface eth0", "ip address 10.0.0.1 255.255.255.0"],
            )

            mock_conn.send_config_set.assert_called_once()
            assert result.output == "config applied"
            assert result.cached is False

    @pytest.mark.asyncio
    async def test_configure_not_connected(
        self, broker: SSHBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Configure without connection raises."""
        with pytest.raises(NotConnectedError):
            await broker.configure(connection_handle, ["interface eth0"])

    @pytest.mark.asyncio
    async def test_configure_error(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Configure failure raises ConfigurationError."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_config_set.side_effect = RuntimeError("config failed")
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)

            with pytest.raises(ConfigurationError):
                await broker.configure(connection_handle, ["interface eth0"])


class TestNetmikoGetEdit:
    """get/edit delegate to execute/configure."""

    @pytest.mark.asyncio
    async def test_get_delegates_to_execute(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Get delegates to execute for Netmiko too."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.return_value = "Interface Status eth0: up"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            result = await broker.get(connection_handle, "show interfaces")

            mock_conn.send_command.assert_called_once_with("show interfaces")
            assert "Interface Status" in result.output

    @pytest.mark.asyncio
    async def test_edit_delegates_to_configure(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Edit parses and delegates to configure."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_config_set.return_value = "ok"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            result = await broker.edit(
                connection_handle,
                "interface eth0\nip address 10.0.0.1 255.255.255.0",
            )

            mock_conn.send_config_set.assert_called_once()
            call_args = mock_conn.send_config_set.call_args[0][0]
            assert call_args == ["interface eth0", "ip address 10.0.0.1 255.255.255.0"]
            assert result.output == "ok"


class TestNetmikoSendInteractive:
    """send_interactive via Netmiko."""

    @pytest.mark.asyncio
    async def test_send_interactive_success(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Interactive sequence via Netmiko concatenates outputs."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.side_effect = ["output1", "output2"]
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            result = await broker.send_interactive(
                connection_handle,
                [("cmd1", "prompt1"), ("cmd2", "prompt2")],
            )

            assert mock_conn.send_command.call_count == 2
            assert result.output == "output1output2"

    @pytest.mark.asyncio
    async def test_send_interactive_with_hidden_flag_disables_cmd_verify(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Hidden input sets cmd_verify=False without leaking to later steps."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.side_effect = ["Password:", "Router#", "12:00"]
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            result = await broker.send_interactive(
                connection_handle,
                [
                    ("enable", "Password:", False),
                    ("s3cr3t", "#", True),
                    ("show clock", "#", False),
                ],
            )

            assert result.output == "Password:Router#12:00"
            calls = mock_conn.send_command.call_args_list
            assert len(calls) == 3
            assert "cmd_verify" not in calls[0].kwargs
            assert calls[1].kwargs["cmd_verify"] is False
            assert "cmd_verify" not in calls[2].kwargs

    @pytest.mark.asyncio
    async def test_send_interactive_hidden_respects_explicit_cmd_verify(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Caller-supplied cmd_verify is preserved even when hidden=True."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.return_value = "Router#"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            await broker.send_interactive(
                connection_handle,
                [("s3cr3t", "#", True)],
                cmd_verify=True,
            )

            assert mock_conn.send_command.call_args.kwargs["cmd_verify"] is True

    @pytest.mark.asyncio
    async def test_send_interactive_two_tuple_does_not_force_cmd_verify(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """2-tuple events do not force cmd_verify=False."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.return_value = "ok"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            await broker.send_interactive(
                connection_handle,
                [("copy run start", "Destination filename")],
            )

            assert "cmd_verify" not in mock_conn.send_command.call_args.kwargs

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("prompt", "non_matching"),
        [
            ("Source filename []?", "Source filename ?"),
            ("[confirm]", "c"),
            ("Continue? [y/n]", "Continue? y"),
        ],
    )
    async def test_send_interactive_escapes_literal_prompt_metacharacters(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
        prompt: str,
        non_matching: str,
    ) -> None:
        """Literal prompts with regex metacharacters are escaped with re.escape."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.return_value = prompt
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            await broker.send_interactive(
                connection_handle,
                [("reload", prompt)],
            )

            expect_string = mock_conn.send_command.call_args.kwargs["expect_string"]
            assert expect_string == re.escape(prompt)
            compiled = re.compile(expect_string)
            assert compiled.search(prompt) is not None
            assert compiled.search(non_matching) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pattern", ["^Router#$", "^.*confirm.*$"])
    async def test_send_interactive_passes_anchored_regex_verbatim(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
        pattern: str,
    ) -> None:
        """Prompts anchored with ^ and $ are passed unescaped as regexes."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.return_value = "ok"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            await broker.send_interactive(
                connection_handle,
                [("reload", pattern)],
            )

            assert mock_conn.send_command.call_args.kwargs["expect_string"] == pattern

    @pytest.mark.asyncio
    async def test_send_interactive_empty_expect_uses_none(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Empty expect string passes expect_string=None to wait for device prompt."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.return_value = "done\nRouter#"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            await broker.send_interactive(
                connection_handle,
                [("y", "")],
            )

            assert mock_conn.send_command.call_args.kwargs["expect_string"] is None

    @pytest.mark.asyncio
    async def test_send_interactive_translates_timeout_ops(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """timeout_ops is mapped to read_timeout and not forwarded to Netmiko."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.return_value = "ok"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            await broker.send_interactive(
                connection_handle,
                [("copy tftp flash", "Address")],
                timeout_ops=45,
            )

            call_kwargs = mock_conn.send_command.call_args.kwargs
            assert call_kwargs["read_timeout"] == 45
            assert "timeout_ops" not in call_kwargs

    @pytest.mark.asyncio
    async def test_send_interactive_preserves_explicit_read_timeout(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Explicit read_timeout wins over timeout_ops while stripping timeout_ops."""
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.return_value = "ok"
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            await broker.send_interactive(
                connection_handle,
                [("copy tftp flash", "Address")],
                timeout_ops=45,
                read_timeout=60,
            )

            call_kwargs = mock_conn.send_command.call_args.kwargs
            assert call_kwargs["read_timeout"] == 60
            assert "timeout_ops" not in call_kwargs

    @pytest.mark.asyncio
    async def test_send_interactive_timeout_maps_to_timeout_error(
        self,
        broker: SSHBroker,
        connection_config: ConnectionConfig,
        connection_handle: ConnectionHandle,
    ) -> None:
        """Netmiko ReadTimeout raises TimeoutError."""
        from netmiko.exceptions import ReadTimeout

        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_conn.send_command.side_effect = ReadTimeout("timed out")
            mock_connect.return_value = mock_conn

            await broker.connect(connection_config)
            with pytest.raises(TimeoutError):
                await broker.send_interactive(
                    connection_handle,
                    [("reload", "[confirm]")],
                )

    @pytest.mark.asyncio
    async def test_send_interactive_not_connected(
        self, broker: SSHBroker, connection_handle: ConnectionHandle
    ) -> None:
        """Interactive without connection raises."""
        with pytest.raises(NotConnectedError):
            await broker.send_interactive(connection_handle, [("cmd", "prompt")])


class TestNetmikoBackendMetadata:
    """Backend is tracked per-device and survives reconnect."""

    @pytest.mark.asyncio
    async def test_metadata_backend_reflects_choice(self, broker: SSHBroker) -> None:
        """Connection metadata includes backend name."""
        config = _netmiko_config()
        with patch("huginn.brokers.ssh.ConnectHandler") as mock_connect:
            mock_conn = MagicMock()
            mock_connect.return_value = mock_conn

            handle = await broker.connect(config)

            assert handle.metadata["backend"] == "netmiko"

    @pytest.mark.asyncio
    async def test_mixed_backends_coexist(self) -> None:
        """Two devices can use different backends simultaneously."""
        from unittest.mock import AsyncMock

        b = SSHBroker(broker_id="mixed")

        config_scrapli = ConnectionConfig(
            device_name="r1",
            host="192.0.2.10",
            port=22,
            os="nxos",
            credentials={"username": "admin", "password": "secret"},
            options={"ssh_transport": "scrapli"},
        )
        config_netmiko = ConnectionConfig(
            device_name="r2",
            host="192.0.2.11",
            port=22,
            os="nxos",
            credentials={"username": "admin", "password": "secret"},
            options={"ssh_transport": "netmiko"},
        )

        with patch("huginn.brokers.ssh.AsyncScrapli") as mock_scrapli:
            mock_driver = AsyncMock()
            mock_scrapli.return_value = mock_driver
            h1 = await b.connect(config_scrapli)
            assert h1.metadata["backend"] == "scrapli"
            assert b._backends["r1"] == "scrapli"

        with patch("huginn.brokers.ssh.ConnectHandler") as mock_netmiko:
            mock_conn = MagicMock()
            mock_netmiko.return_value = mock_conn
            h2 = await b.connect(config_netmiko)
            assert h2.metadata["backend"] == "netmiko"
            assert b._backends["r2"] == "netmiko"

        # Both still tracked
        assert len(b._connections) == 2
        assert b._backends["r1"] == "scrapli"
        assert b._backends["r2"] == "netmiko"
