"""OS to platform/device-type mappings for SSH brokers.

Maps Huginn's testbed ``os`` identifiers to the platform strings used by
Scrapli and Netmiko. Both mappings cover the same set of OS values so that
either backend can be selected without changing the testbed.
"""

from huginn.brokers.exceptions import ConnectionError

# Mapping from testbed OS identifiers to Scrapli platform strings.
# See: https://carlmontanari.github.io/scrapli/user_guide/project_details/#supported-platforms
# TODO: Refactor to use OS enums from core inventory module when implemented.
OS_TO_SCRAPLI_PLATFORM: dict[str, str] = {
    "ios": "cisco_iosxe",
    "iosxe": "cisco_iosxe",
    "nxos": "cisco_nxos",
    # ACI leaf and spine switches run an NX-OS-derived OS with an NX-OS-like CLI.
    "aci": "cisco_nxos",
    "iosxr": "cisco_iosxr",
    "eos": "arista_eos",
    "junos": "juniper_junos",
    # SD-WAN controllers and vEdge routers (Viptela OS). Scrapli has no core
    # Viptela platform, so they use the generic driver and SCRAPLI_ON_OPEN.
    "viptela": "generic",
    # The ISE admin CLI is IOS-like and accepts "terminal length 0".
    "ise": "cisco_iosxe",
}

# Appended to every command sent to these OSes, to turn off paging.
COMMAND_SUFFIX: dict[str, str] = {
    # The ISE CLI accepts "terminal length 0" but still pages some commands.
    "ise": " | nomore",
    # SD-WAN controllers still page output longer than a screen after the
    # on-open "paginate false", and scrapli then times out waiting for a prompt.
    "viptela": " | nomore",
}

# Commands the scrapli generic driver sends after login, keyed by OS. Core
# platforms turn off paging themselves.
SCRAPLI_ON_OPEN: dict[str, str] = {
    "viptela": "paginate false",
}

# Mapping from testbed OS identifiers to Netmiko device_type strings.
# See: https://github.com/ktbyers/netmiko/blob/develop/netmiko/ssh_dispatcher.py
OS_TO_NETMIKO_DEVICE_TYPE: dict[str, str] = {
    "ios": "cisco_ios",
    "iosxe": "cisco_ios",
    "nxos": "cisco_nxos",
    # ACI leaf/spine switches run an NX-OS-derived OS; Netmiko's cisco_nxos
    # handles them. APIC controllers (os: apic) are a separate product and are
    # not yet handled by the SSH broker.
    "aci": "cisco_nxos",
    "iosxr": "cisco_xr",
    "eos": "arista_eos",
    "junos": "juniper",
    "viptela": "cisco_viptela",
    "ise": "cisco_ios",
}


def get_scrapli_platform(os: str | None) -> str:
    """Map testbed OS identifier to Scrapli platform string.

    Args:
        os: The testbed OS identifier (e.g., "nxos", "iosxe").

    Returns:
        The Scrapli platform string (e.g., "cisco_nxos").

    Raises:
        ConnectionError: If the OS is not provided or not supported.
    """
    if os is None:
        raise ConnectionError("OS must be specified in connection config")

    platform = OS_TO_SCRAPLI_PLATFORM.get(os)
    if platform is None:
        supported = ", ".join(sorted(OS_TO_SCRAPLI_PLATFORM.keys()))
        raise ConnectionError(f"Unsupported OS '{os}'. Supported: {supported}")
    return platform


def get_netmiko_device_type(os: str | None) -> str:
    """Map testbed OS identifier to Netmiko device_type string.

    Args:
        os: The testbed OS identifier (e.g., "nxos", "iosxe").

    Returns:
        The Netmiko device_type string (e.g., "cisco_ios").

    Raises:
        ConnectionError: If the OS is not provided or not supported.
    """
    if os is None:
        raise ConnectionError("OS must be specified in connection config")

    device_type = OS_TO_NETMIKO_DEVICE_TYPE.get(os)
    if device_type is None:
        supported = ", ".join(sorted(OS_TO_NETMIKO_DEVICE_TYPE.keys()))
        raise ConnectionError(f"Unsupported OS '{os}'. Supported: {supported}")
    return device_type
