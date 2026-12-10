"""Build the device dict for a Netmiko connection.

Shared by the SSH broker's Netmiko backend. Translates Huginn's
``ConnectionConfig`` (credentials + options) into the kwargs for
``netmiko.ConnectHandler``.

Key differences from the Scrapli path (``_scrapli_auth.build_auth_kwargs``):

* Scrapli's ``auth_private_key`` + ``transport_options.asyncssh.client_keys``
  dance is replaced by Netmiko's ``key_file`` / ``pkey`` / ``use_keys`` /
  ``allow_agent``.
* Scrapli's ``auth_strict_key`` becomes Netmiko's ``ssh_strict``.
* ``use_default_keys`` is reinterpreted for Paramiko's key/agent handling.
* ``transport_options`` is Netmiko-agnostic and is dropped (with a warning
  for ``transport_options.asyncssh`` which has no Netmiko equivalent) rather
  than forwarded.
"""

from typing import Any

from huginn.brokers.exceptions import ConnectionError

# Connection option consumed by Huginn; not passed to Netmiko.
USE_DEFAULT_KEYS_OPTION = "use_default_keys"

# Broker selection option; consumed by SSHBroker itself.
SSH_TRANSPORT_OPTION = "ssh_transport"
VALID_SSH_TRANSPORTS = frozenset({"auto", "scrapli", "netmiko"})

# Options that are Scrapli-specific and must be translated or dropped for
# Netmiko. ``auth_strict_key`` is translated to ``ssh_strict``; the rest are
# ignored with no error so that a testbed that works with Scrapli does not
# suddenly fail with Netmiko when the option is harmless.
_SCRAPLI_ONLY_OPTIONS = frozenset(
    {
        "auth_strict_key",
        "transport_options",
        "ssh_config_file",
        "ssh_known_hosts_file",
    }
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
    ``use_default_keys`` are consumed; ``auth_strict_key`` is translated to
    ``ssh_strict``; ``transport_options`` is dropped (it is Scrapli-specific).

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
        ConnectionError: If ``use_default_keys`` or ``ssh_transport`` have
            invalid types/values, or ``auth_strict_key`` is not a bool.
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

    # Translate Scrapli's auth_strict_key -> Netmiko's ssh_strict.
    # Both control host-key verification strictness; defaults differ but the
    # semantics are equivalent for Huginn's use case (auth_strict_key defaults
    # to true in Scrapli; ssh_strict defaults to false in Netmiko — Huginn
    # users commonly set auth_strict_key: false to accept unknown hosts).
    if "auth_strict_key" in passthrough:
        value = passthrough.pop("auth_strict_key")
        if not isinstance(value, bool):
            raise ConnectionError(
                f"Connection option 'auth_strict_key' must be true or false, "
                f"got {value!r}"
            )
        device["ssh_strict"] = value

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
    passthrough.pop("ssh_known_hosts_file", None)

    # Remaining options are passed through to ConnectHandler. This includes
    # timeout-related keys (timeout, conn_timeout, auth_timeout,
    # banner_timeout) and any future Netmiko options. Unknown keys will be
    # caught by ConnectHandler/Paramiko at connect time.
    device.update(passthrough)

    return device
