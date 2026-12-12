"""Tests for Netmiko error translation."""

from unittest.mock import Mock

import pytest
from paramiko.ssh_exception import BadHostKeyException, SSHException

from huginn.brokers import AuthenticationError, ConnectionError, TimeoutError
from huginn.brokers._netmiko_errors import (
    translate_netmiko_command_error,
    translate_netmiko_open_error,
)


class TestTranslateNetmikoOpenError:
    """Open-time errors map to broker exceptions."""

    def test_authentication_error(self) -> None:
        """Paramiko auth failure becomes AuthenticationError."""
        try:
            from paramiko.ssh_exception import AuthenticationException

            err = AuthenticationException("bad creds")
            result = translate_netmiko_open_error(err, host="10.0.0.1")
            assert isinstance(result, AuthenticationError)
            assert "10.0.0.1" in str(result)
        except ImportError:
            pytest.skip("paramiko not installed")

    def test_netmiko_authentication_error(self) -> None:
        """Netmiko auth failure becomes AuthenticationError."""
        try:
            from netmiko.exceptions import NetmikoAuthenticationException

            err = NetmikoAuthenticationException("auth failed")
            result = translate_netmiko_open_error(err, host="10.0.0.1")
            assert isinstance(result, AuthenticationError)
        except ImportError:
            pytest.skip("netmiko not installed")

    @pytest.mark.parametrize(
        "rejection",
        [
            SSHException("Server 'router' not found in known_hosts"),
            BadHostKeyException("router", Mock(), Mock()),
        ],
    )
    @pytest.mark.parametrize("wrapped", [True, False])
    def test_host_key_rejection(self, rejection: SSHException, wrapped: bool) -> None:
        """Identify direct and Netmiko-wrapped Paramiko host key failures."""
        from netmiko.exceptions import NetmikoTimeoutException

        error = rejection
        if wrapped:
            error = NetmikoTimeoutException("SSH connection failed")
            error.__context__ = rejection

        result = translate_netmiko_open_error(error, host="router")

        assert isinstance(result, ConnectionError)
        assert "host key" in str(result).lower()
        assert "router" in str(result)

    def test_timeout_error(self) -> None:
        """Timeout becomes TimeoutError."""
        try:
            from netmiko.exceptions import NetmikoTimeoutException

            err = NetmikoTimeoutException("timed out")
            result = translate_netmiko_open_error(err, host="10.0.0.1")
            assert isinstance(result, TimeoutError)
            assert "timed out" in str(result).lower()
        except ImportError:
            pytest.skip("netmiko not installed")

    def test_netmiko_connection_error(self) -> None:
        """Generic Netmiko connection failure becomes ConnectionError."""
        try:
            from netmiko.exceptions import ConnectionException

            err = ConnectionException("refused")
            result = translate_netmiko_open_error(err, host="10.0.0.1")
            assert isinstance(result, ConnectionError)
        except ImportError:
            pytest.skip("netmiko not installed")

    def test_generic_error_becomes_connection_error(self) -> None:
        """Unknown error becomes ConnectionError with host name."""
        result = translate_netmiko_open_error(
            OSError("connection lost"), host="192.0.2.1"
        )
        assert isinstance(result, ConnectionError)
        assert "192.0.2.1" in str(result)

    def test_empty_message_uses_type_name(self) -> None:
        """Empty message falls back to type name."""
        result = translate_netmiko_open_error(OSError(), host="192.0.2.1")
        assert isinstance(result, ConnectionError)
        assert "OSError" in str(result)


class TestTranslateNetmikoCommandError:
    """Command-time errors map to broker exceptions."""

    def test_read_timeout_becomes_timeout(self) -> None:
        """ReadTimeout becomes TimeoutError."""
        try:
            from netmiko.exceptions import ReadTimeout

            err = ReadTimeout("read timed out")
            result = translate_netmiko_command_error(err, host="router1")
            assert isinstance(result, TimeoutError)
        except ImportError:
            pytest.skip("netmiko not installed")

    def test_generic_becomes_command_error(self) -> None:
        """Generic error becomes CommandError."""
        from huginn.brokers.exceptions import CommandError

        result = translate_netmiko_command_error(
            RuntimeError("cmd failed"), host="router1"
        )
        assert isinstance(result, CommandError)

    def test_configuration_kind_becomes_configuration_error(self) -> None:
        """Configuration kind becomes ConfigurationError."""
        from huginn.brokers.exceptions import ConfigurationError

        result = translate_netmiko_command_error(
            RuntimeError("config failed"), host="router1", kind="Configuration"
        )
        assert isinstance(result, ConfigurationError)
