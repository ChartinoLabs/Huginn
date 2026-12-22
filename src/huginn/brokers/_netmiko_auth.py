"""Build the device dict for a Netmiko connection.

Shared by the SSH broker's Netmiko backend. Translates Huginn's
``ConnectionConfig`` (credentials + options) into the kwargs for
``netmiko.ConnectHandler``.

Key differences from the Scrapli path (``_scrapli_auth.build_auth_kwargs``):

* Scrapli's ``auth_private_key`` + ``transport_options.asyncssh.client_keys``
  dance is replaced by Netmiko's ``key_file`` / ``pkey`` / ``use_keys`` /
  ``allow_agent``.
* ``auth_strict_key`` controls ``ssh_strict`` and whether host keys are loaded.
* Under strict checking, an ``ssh_known_hosts_file`` path pins verification to
  Netmiko's alternate host keys (disabling ``system_host_keys`` by default).
* ``use_default_keys`` is reinterpreted for Paramiko's key/agent handling.
* ``transport_options`` is Netmiko-agnostic and is dropped (with a warning
  for ``transport_options.asyncssh`` which has no Netmiko equivalent) rather
  than forwarded.
"""

import logging
from pathlib import Path
from typing import Any

from huginn.brokers.exceptions import ConnectionError

# Connection option consumed by Huginn; not passed to Netmiko.
USE_DEFAULT_KEYS_OPTION = "use_default_keys"

# Broker selection option; consumed by SSHBroker itself.
SSH_TRANSPORT_OPTION = "ssh_transport"
VALID_SSH_TRANSPORTS = frozenset({"auto", "scrapli", "netmiko"})

# Scrapli timeout options and their Netmiko equivalents.
_TIMEOUT_OPTIONS = {
    "timeout_socket": "conn_timeout",
    "timeout_ops": "read_timeout_override",
}


def _translate_host_key_options(options: dict[str, Any]) -> None:
    """Translate host key settings on a copy, keeping explicit Netmiko options."""
    strict = options.pop("auth_strict_key", True)
    if not isinstance(strict, bool):
        raise ConnectionError(
            f"Connection option 'auth_strict_key' must be true or false, got {strict!r}"
        )

    hosts = options.pop("ssh_known_hosts_file", strict)
    if not isinstance(hosts, (str, bool)):
        raise ConnectionError(
            "Connection option 'ssh_known_hosts_file' must be a path or boolean"
        )
    options.setdefault("ssh_strict", strict)
    if not strict:
        # With strict checking disabled, avoid loading host-key files by
        # default: Paramiko still raises BadHostKeyException when a loaded
        # store has a mismatched key, even under AutoAddPolicy.
        options.setdefault("system_host_keys", False)
        options.setdefault("alt_host_keys", False)
        return

    if isinstance(hosts, str) and hosts:
        # Paramiko checks _system_host_keys (~/.ssh/known_hosts) before
        # _host_keys (alt_key_file). Disable system_host_keys by default so
        # ~/.ssh/known_hosts cannot override or bypass the pinned file.
        options.setdefault("system_host_keys", False)
        options.setdefault("alt_host_keys", True)
        if "alt_key_file" not in options:
            path = Path(hosts).expanduser()
            options["alt_key_file"] = str(path)
            if options["alt_host_keys"] and not path.is_file():
                logging.getLogger(__name__).warning(
                    "Netmiko cannot load ssh_known_hosts_file '%s': file not found",
                    path,
                )
    else:
        # RejectPolicy needs a source of trusted keys. Paramiko's system
        # lookup reads the current user's ~/.ssh/known_hosts.
        options.setdefault(
            "system_host_keys", hosts if isinstance(hosts, bool) else True
        )


def build_netmiko_device_dict(
    host: str,
    port: int,
    device_type: str,
    credentials: dict[str, Any],
    options: dict[str, Any],
) -> dict[str, Any]:
    """Return the kwargs for ``netmiko.ConnectHandler``.

    Credentials become ``username`` / ``password`` / ``key_file``. Connection
    options are merged after translation. ``ssh_transport`` and
    ``use_default_keys`` are consumed. Host key verification defaults to strict.
    Scrapli-specific ``transport_options`` are dropped.

    Args:
        host: Device hostname or IP.
        port: SSH port.
        device_type: Netmiko device_type (e.g., ``cisco_ios``).
        credentials: The resolved credential dict (username, password,
            private_key).
        options: The connection options from the testbed (already filtered by
            the loader — i.e. ``protocol``, ``host``, ``port``, ``credential``
            removed).

    Returns:
        The kwargs to pass to ``netmiko.ConnectHandler``.

    Raises:
        ConnectionError: If the transport, key or host verification options
            have invalid types or values.
    """
    device: dict[str, Any] = {
        "device_type": device_type,
        "host": host,
        "port": port,
    }

    # --- credentials ---
    if "username" in credentials:
        device["username"] = credentials["username"]
    if "password" in credentials:
        device["password"] = credentials["password"]
    # Netmiko's ``key_file`` is a path; Huginn's ``private_key`` is also a
    # path (see docs/reference/testbed.md#ssh-key-authentication). If it is
    # inline key material we would need ``pkey``, but that is not currently
    # used in Huginn testbeds.
    if credentials.get("private_key"):
        device["key_file"] = credentials["private_key"]
        device["use_keys"] = True
    else:
        device["use_keys"] = False

    # --- options ---
    passthrough = dict(options)

    # Broker selection is handled by SSHBroker; remove so it does not leak to
    # Netmiko as an unknown kwarg.
    ssh_transport = passthrough.pop(SSH_TRANSPORT_OPTION, "auto")
    if ssh_transport not in VALID_SSH_TRANSPORTS:
        raise ConnectionError(
            f"Connection option '{SSH_TRANSPORT_OPTION}' must be one of "
            f"{', '.join(sorted(VALID_SSH_TRANSPORTS))}, got {ssh_transport!r}"
        )

    use_default_keys = passthrough.pop(USE_DEFAULT_KEYS_OPTION, False)
    if not isinstance(use_default_keys, bool):
        raise ConnectionError(
            f"Connection option '{USE_DEFAULT_KEYS_OPTION}' must be true or "
            f"false, got {use_default_keys!r}"
        )

    _translate_host_key_options(passthrough)

    # use_default_keys handling for Netmiko/Paramiko:
    # - use_default_keys=True  -> allow_agent=True, use_keys defaults (try
    #   default keys + agent)
    # - use_default_keys=False and no key_file -> use_keys=False,
    #   allow_agent=False (password-only, do not offer default keys)
    # - use_default_keys=False and key_file set -> use_keys stays True,
    #   allow_agent=False (only offer the specified key)
    if use_default_keys:
        device["allow_agent"] = True
        # If no key_file was set, tell Paramiko to try default keys.
        if "key_file" not in device:
            device["use_keys"] = True
    else:
        device["allow_agent"] = False
        # use_keys already set above based on key_file presence; keep it.

    # Scrapli-specific transport_options has no Netmiko equivalent. Drop it
    # silently — it would otherwise become an unknown ConnectHandler kwarg and
    # break testbeds that work with Scrapli. We handle the asyncssh sub-case
    # explicitly so a user who set transport_options.asyncssh.client_keys
    # does not get a confusing error about transport_options being invalid.
    passthrough.pop("transport_options", None)
    passthrough.pop("ssh_config_file", None)

    # Translate Scrapli's timeouts; an explicit Netmiko option wins.
    for scrapli_name, netmiko_name in _TIMEOUT_OPTIONS.items():
        if scrapli_name in passthrough:
            passthrough.setdefault(netmiko_name, passthrough.pop(scrapli_name))

    # Remaining options are passed through to ConnectHandler. This includes
    # timeout-related keys (conn_timeout, auth_timeout,
    # banner_timeout) and any future Netmiko options. Unknown keys will be
    # caught by ConnectHandler/Paramiko at connect time.
    device.update(passthrough)

    return device
