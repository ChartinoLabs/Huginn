"""Tests for Netmiko device dict building."""

import logging
from pathlib import Path
from typing import Any

import pytest
from netmiko import ConnectHandler

from huginn.brokers import ConnectionError
from huginn.brokers._netmiko_auth import build_netmiko_device_dict


def _device(
    credentials: dict[str, Any],
    options: dict[str, Any] | None = None,
    host: str = "192.0.2.10",
    port: int = 22,
    device_type: str = "cisco_ios",
) -> dict[str, Any]:
    """Build a Netmiko device dict via the helper."""
    return build_netmiko_device_dict(
        host=host,
        port=port,
        device_type=device_type,
        credentials=credentials,
        options=options or {},
    )


PASSWORD_ONLY = {"username": "admin", "password": "secret"}
WITH_KEY = {
    "username": "admin",
    "password": "secret",
    "private_key": "/home/admin/.ssh/id_rsa",
}


class TestBuildNetmikoDeviceDict:
    """Credentials and basic options."""

    def test_password_only_sets_username_password_and_no_keys(self) -> None:
        """Without a key, use_keys is False and allow_agent is False."""
        d = _device(PASSWORD_ONLY)

        assert d["username"] == "admin"
        assert d["password"] == "secret"
        assert d["use_keys"] is False
        assert d["allow_agent"] is False
        assert "key_file" not in d

    def test_private_key_sets_key_file_and_use_keys(self) -> None:
        """A private_key becomes key_file with use_keys True."""
        d = _device(WITH_KEY)

        assert d["key_file"] == "/home/admin/.ssh/id_rsa"
        assert d["use_keys"] is True
        assert d["allow_agent"] is False

    def test_empty_private_key_counts_as_unset(self) -> None:
        """An empty private_key string is treated as no key."""
        d = _device({**PASSWORD_ONLY, "private_key": ""})

        assert "key_file" not in d
        assert d["use_keys"] is False

    def test_host_and_port_and_device_type_are_set(self) -> None:
        """Host, port and device_type are passed through."""
        d = _device(PASSWORD_ONLY, host="10.0.0.1", port=2022, device_type="cisco_nxos")

        assert d["host"] == "10.0.0.1"
        assert d["port"] == 2022
        assert d["device_type"] == "cisco_nxos"

    def test_use_default_keys_true_allows_agent_and_keys(self) -> None:
        """use_default_keys: true enables agent and default key loading."""
        d = _device(PASSWORD_ONLY, {"use_default_keys": True})

        assert d["allow_agent"] is True
        assert d["use_keys"] is True
        assert "use_default_keys" not in d

    def test_use_default_keys_with_key_keeps_that_key(self) -> None:
        """use_default_keys with a key keeps the key and enables agent."""
        d = _device(WITH_KEY, {"use_default_keys": True})

        assert d["key_file"] == "/home/admin/.ssh/id_rsa"
        assert d["use_keys"] is True
        assert d["allow_agent"] is True

    def test_use_default_keys_false_is_consumed(self) -> None:
        """use_default_keys: false is consumed and keeps keys off."""
        d = _device(PASSWORD_ONLY, {"use_default_keys": False})

        assert d["allow_agent"] is False
        assert d["use_keys"] is False
        assert "use_default_keys" not in d

    def test_invalid_use_default_keys_raises(self) -> None:
        """Non-boolean use_default_keys is rejected."""
        with pytest.raises(ConnectionError, match="use_default_keys"):
            _device(PASSWORD_ONLY, {"use_default_keys": "yes"})

    def test_ssh_transport_option_is_consumed(self) -> None:
        """ssh_transport is consumed and not passed to ConnectHandler."""
        d = _device(PASSWORD_ONLY, {"ssh_transport": "netmiko"})

        assert "ssh_transport" not in d
        assert d["use_keys"] is False

    def test_invalid_ssh_transport_raises(self) -> None:
        """Invalid ssh_transport value is rejected."""
        with pytest.raises(ConnectionError, match="ssh_transport"):
            _device(PASSWORD_ONLY, {"ssh_transport": "invalid"})

    def test_auth_strict_key_translated_to_ssh_strict(self) -> None:
        """auth_strict_key=False disables strict checking and all host-key stores."""
        d = _device(PASSWORD_ONLY, {"auth_strict_key": False})

        assert d["ssh_strict"] is False
        assert d["system_host_keys"] is False
        assert d["alt_host_keys"] is False
        assert "alt_key_file" not in d
        assert "auth_strict_key" not in d

    @pytest.mark.parametrize("options", [{}, {"auth_strict_key": True}])
    def test_strict_loads_known_hosts(self, options: dict[str, bool]) -> None:
        """By default and with explicit strict checking, load trusted host keys."""
        d = _device(PASSWORD_ONLY, options)

        assert d["ssh_strict"] is True
        assert d["system_host_keys"] is True
        assert "alt_host_keys" not in d
        assert "alt_key_file" not in d
        assert "auth_strict_key" not in d

    def test_netmiko_host_key_options_win(self) -> None:
        """Each explicit backend option takes precedence over translation."""
        overrides = {
            "ssh_strict": False,
            "system_host_keys": False,
            "alt_host_keys": False,
            "alt_key_file": "native_hosts",
        }
        options = {
            "auth_strict_key": True,
            "ssh_known_hosts_file": "lab_hosts",
            **overrides,
        }
        d = _device(PASSWORD_ONLY, options)

        for key, value in overrides.items():
            assert d[key] == value
        assert "ssh_known_hosts_file" not in d
        assert options["ssh_known_hosts_file"] == "lab_hosts"

    def test_explicit_system_host_keys_true_wins_with_pinned_file(
        self, tmp_path: Path
    ) -> None:
        """Explicit system_host_keys=True is kept alongside a pinned file."""
        hosts = tmp_path / "known_hosts"
        hosts.touch()
        d = _device(
            PASSWORD_ONLY,
            {"ssh_known_hosts_file": str(hosts), "system_host_keys": True},
        )

        assert d["ssh_strict"] is True
        assert d["system_host_keys"] is True
        assert d["alt_host_keys"] is True
        assert d["alt_key_file"] == str(hosts)

    def test_invalid_auth_strict_key_raises(self) -> None:
        """Non-boolean auth_strict_key is rejected."""
        with pytest.raises(ConnectionError, match="auth_strict_key"):
            _device(PASSWORD_ONLY, {"auth_strict_key": "maybe"})

    def test_transport_options_is_dropped(self) -> None:
        """Scrapli's transport_options is dropped for Netmiko."""
        d = _device(
            PASSWORD_ONLY, {"transport_options": {"asyncssh": {"client_keys": None}}}
        )

        assert "transport_options" not in d

    def test_extra_options_are_passed_through(self) -> None:
        """Unknown options are passed through to ConnectHandler."""
        d = _device(PASSWORD_ONLY, {"conn_timeout": 10, "banner_timeout": 15})

        assert d["conn_timeout"] == 10
        assert d["banner_timeout"] == 15

    def test_ssh_known_hosts_file_translated(self, tmp_path: Path) -> None:
        """A pinned known_hosts file uses alt_host_keys and disables system lookup."""
        hosts = tmp_path / "known_hosts"
        hosts.touch()
        d = _device(
            PASSWORD_ONLY,
            {"ssh_config_file": "/tmp/config", "ssh_known_hosts_file": str(hosts)},
        )

        assert "ssh_config_file" not in d
        assert "ssh_known_hosts_file" not in d
        assert d["ssh_strict"] is True
        assert d["system_host_keys"] is False
        assert d["alt_host_keys"] is True
        assert d["alt_key_file"] == str(hosts)

    def test_auth_strict_key_false_ignores_known_hosts_file(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """auth_strict_key=False disables both host-key stores even with a file set."""
        monkeypatch.setattr(logging.getLogger("huginn"), "propagate", True)
        hosts = tmp_path / "missing_known_hosts"
        d = _device(
            PASSWORD_ONLY,
            {"auth_strict_key": False, "ssh_known_hosts_file": str(hosts)},
        )

        assert d["ssh_strict"] is False
        assert d["system_host_keys"] is False
        assert d["alt_host_keys"] is False
        assert "alt_key_file" not in d
        assert "ssh_known_hosts_file" not in d
        assert caplog.text == ""

    def test_auth_strict_key_false_with_boolean_known_hosts(self) -> None:
        """auth_strict_key=False keeps host-key stores disabled even with True."""
        d = _device(
            PASSWORD_ONLY,
            {"auth_strict_key": False, "ssh_known_hosts_file": True},
        )

        assert d["ssh_strict"] is False
        assert d["system_host_keys"] is False
        assert d["alt_host_keys"] is False
        assert "ssh_known_hosts_file" not in d

    @pytest.mark.parametrize("lookup", [True, False])
    def test_known_hosts_default_lookup(self, lookup: bool) -> None:
        """A boolean lookup option controls file loading independently of policy."""
        d = _device(PASSWORD_ONLY, {"ssh_known_hosts_file": lookup})

        assert d["ssh_strict"] is True
        assert d["system_host_keys"] is lookup
        assert "alt_host_keys" not in d
        assert "alt_key_file" not in d
        assert "ssh_known_hosts_file" not in d

    def test_empty_known_hosts_file_uses_system_host_keys(self) -> None:
        """An empty ssh_known_hosts_file string under strict mode uses system lookup."""
        d = _device(PASSWORD_ONLY, {"ssh_known_hosts_file": ""})

        assert d["ssh_strict"] is True
        assert d["system_host_keys"] is True
        assert "alt_host_keys" not in d
        assert "alt_key_file" not in d
        assert "ssh_known_hosts_file" not in d

    def test_invalid_known_hosts_option_raises(self) -> None:
        """Do not silently drop a malformed host key setting."""
        with pytest.raises(ConnectionError, match="ssh_known_hosts_file"):
            _device(PASSWORD_ONLY, {"ssh_known_hosts_file": 123})

    def test_missing_known_hosts_file_warns(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Warn when Netmiko would silently skip a missing known_hosts file."""
        monkeypatch.setattr(logging.getLogger("huginn"), "propagate", True)
        path = tmp_path / "missing"
        d = _device(PASSWORD_ONLY, {"ssh_known_hosts_file": str(path)})

        assert d["ssh_strict"] is True
        assert d["system_host_keys"] is False
        assert d["alt_host_keys"] is True
        assert str(path) in caplog.text

    def test_scrapli_timeouts_are_translated(self) -> None:
        """Netmiko accepts the timeouts shown in the testbed reference."""
        d = _device(PASSWORD_ONLY, {"timeout_socket": 30, "timeout_ops": 60})

        driver = ConnectHandler(**d, auto_connect=False)
        assert driver.conn_timeout == 30
        assert driver.read_timeout_override == 60

    def test_explicit_netmiko_timeout_wins(self) -> None:
        """A native Netmiko option takes precedence over the Scrapli name."""
        d = _device(PASSWORD_ONLY, {"timeout_socket": 30, "conn_timeout": 5})

        assert d["conn_timeout"] == 5
        assert "timeout_socket" not in d
