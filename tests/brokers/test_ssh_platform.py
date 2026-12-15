"""Tests for OS to platform/device_type mappings."""

import pytest

from huginn.brokers import ConnectionError
from huginn.brokers._ssh_platform import (
    OS_TO_NETMIKO_DEVICE_TYPE,
    OS_TO_SCRAPLI_PLATFORM,
    get_netmiko_device_type,
    get_scrapli_platform,
)


class TestScrapliPlatformMapping:
    """All Huginn OS values map to expected Scrapli platforms."""

    @pytest.mark.parametrize(
        ("os_name", "expected"),
        sorted(OS_TO_SCRAPLI_PLATFORM.items()),
    )
    def test_all_os_have_scrapli_mapping(self, os_name: str, expected: str) -> None:
        """Every defined OS maps without error."""
        assert get_scrapli_platform(os_name) == expected

    def test_missing_os_raises(self) -> None:
        """None OS raises ConnectionError."""
        with pytest.raises(ConnectionError, match="OS must be specified"):
            get_scrapli_platform(None)

    def test_unsupported_os_raises(self) -> None:
        """Unknown OS raises ConnectionError listing supported values."""
        with pytest.raises(ConnectionError, match="Unsupported OS"):
            get_scrapli_platform("unknown_os")


class TestNetmikoDeviceTypeMapping:
    """All Huginn OS values map to expected Netmiko device_types."""

    @pytest.mark.parametrize(
        ("os_name", "expected"),
        sorted(OS_TO_NETMIKO_DEVICE_TYPE.items()),
    )
    def test_all_os_have_netmiko_mapping(self, os_name: str, expected: str) -> None:
        """Every defined OS maps without error."""
        assert get_netmiko_device_type(os_name) == expected

    def test_missing_os_raises(self) -> None:
        """None OS raises ConnectionError."""
        with pytest.raises(ConnectionError, match="OS must be specified"):
            get_netmiko_device_type(None)

    def test_unsupported_os_raises(self) -> None:
        """Unknown OS raises ConnectionError."""
        with pytest.raises(ConnectionError, match="Unsupported OS"):
            get_netmiko_device_type("unknown_os")

    def test_scrapli_and_netmiko_cover_same_os_values(self) -> None:
        """Both backends support the same set of Huginn OS identifiers."""
        assert set(OS_TO_SCRAPLI_PLATFORM.keys()) == set(
            OS_TO_NETMIKO_DEVICE_TYPE.keys()
        )

    # Spot checks for known translations (in case dict is refactored)
    def test_ios_maps_to_cisco_ios(self) -> None:
        """Ios maps to cisco_ios."""
        assert get_netmiko_device_type("ios") == "cisco_ios"

    def test_iosxe_maps_to_cisco_ios(self) -> None:
        """Iosxe maps to cisco_ios."""
        assert get_netmiko_device_type("iosxe") == "cisco_ios"

    def test_aci_maps_to_cisco_nxos(self) -> None:
        """Aci maps to cisco_nxos."""
        assert get_netmiko_device_type("aci") == "cisco_nxos"

    def test_iosxr_maps_to_cisco_xr(self) -> None:
        """Iosxr maps to cisco_xr."""
        assert get_netmiko_device_type("iosxr") == "cisco_xr"

    def test_viptela_maps_to_cisco_viptela(self) -> None:
        """Viptela maps to Netmiko's cisco_viptela."""
        assert get_netmiko_device_type("viptela") == "cisco_viptela"

    def test_ise_maps_to_cisco_ios(self) -> None:
        """ISE maps to cisco_ios."""
        assert get_netmiko_device_type("ise") == "cisco_ios"
