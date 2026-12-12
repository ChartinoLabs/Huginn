"""Translate exceptions from Netmiko/Paramiko into broker errors.

Mirrors ``_scrapli_errors.translate_open_error`` for the Netmiko backend.
Netmiko's exception hierarchy (``netmiko.exceptions``) wraps Paramiko's
(``paramiko.ssh_exception``):

* ``NetmikoAuthenticationException`` / ``AuthenticationException`` — bad creds
* ``NetmikoTimeoutException`` — TCP / banner / auth timeout or wrapped
  Paramiko host key rejection
* ``ConnectionException`` — generic connection failure
* ``ReadTimeout`` — command read timed out (used for execute/configure paths)

Any other exception (e.g. ``SSHException``, ``OSError`` from socket) becomes
``ConnectionError`` or ``CommandError`` depending on the caller.
"""

from huginn.brokers.exceptions import (
    AuthenticationError,
    BrokerError,
    CommandError,
    ConfigurationError,
    ConnectionError,
    TimeoutError,
)


def translate_netmiko_open_error(error: Exception, *, host: str) -> BrokerError:
    """Return the broker error for an exception raised while opening a connection.

    Handles exceptions from Netmiko's ``ConnectHandler``.


    Args:
        error: The exception raised by ``ConnectHandler`` / ``establish_connection``.
        host: The host the connection was opened to.

    Returns:
        The broker error to raise from the original exception.
    """
    # Import lazily so the module can be imported even when netmiko is not
    # installed (e.g. on a Linux CI that only has scrapli). The caller
    # (SSHBroker) guards the netmiko path with an import check; this function
    # is only called when netmiko is available.
    try:
        from netmiko.exceptions import (
            ConnectionException as NetmikoConnectionException,
            NetmikoAuthenticationException,
            NetmikoTimeoutException,
        )
        from paramiko.ssh_exception import (
            AuthenticationException as ParamikoAuthExc,
            BadHostKeyException,
            SSHException,
        )

        # Netmiko wraps Paramiko SSH exceptions in NetmikoTimeoutException.
        # RejectPolicy uses a plain SSHException for an unknown host.
        for cause in (error, error.__cause__, error.__context__):
            if isinstance(cause, BadHostKeyException):
                return ConnectionError(
                    f"SSH host key rejected for {host}: key does not match known_hosts"
                )
            if isinstance(cause, SSHException) and "not found in known_hosts" in str(
                cause
            ):
                return ConnectionError(
                    f"SSH host key rejected for {host}: host not found in known_hosts"
                )

        if isinstance(error, NetmikoAuthenticationException | ParamikoAuthExc):
            return AuthenticationError(f"Authentication failed for {host}: {error}")
        if isinstance(error, NetmikoTimeoutException):
            return TimeoutError(f"Connection timed out to {host}: {error}")
        if isinstance(error, NetmikoConnectionException):
            return ConnectionError(f"Connection failed to {host}: {error}")
    except ImportError:
        # netmiko/paramiko not installed — fall through to generic handling.
        pass

    # Paramiko's AuthenticationException may be raised directly — handle by
    # name to avoid a hard import when paramiko is missing.
    if error.__class__.__name__ in (
        "AuthenticationException",
        "NetmikoAuthenticationException",
    ):
        return AuthenticationError(f"Authentication failed for {host}: {error}")
    if error.__class__.__name__ in ("NetmikoTimeoutException", "ReadTimeout"):
        return TimeoutError(f"Connection timed out to {host}: {error}")

    detail = str(error) or type(error).__name__
    return ConnectionError(f"Connection failed to {host}: {detail}")


def translate_netmiko_command_error(
    error: Exception, *, host: str, kind: str = "Command"
) -> BrokerError:
    """Return the broker error for an exception raised during command execution.

    Args:
        error: The exception raised by ``send_command`` / ``send_config_set``.
        host: The host the command was run on.
        kind: Human label for the error message (``"Command"`` or
            ``"Configuration"``).

    Returns:
        The broker error to raise from the original exception.
    """
    try:
        from netmiko.exceptions import ReadTimeout

        if isinstance(error, ReadTimeout):
            return TimeoutError(f"{kind} timed out on {host}: {error}")
    except ImportError:
        pass

    if error.__class__.__name__ == "ReadTimeout":
        return TimeoutError(f"{kind} timed out on {host}: {error}")

    if kind == "Configuration":
        return ConfigurationError(f"{kind} failed on {host}: {error}")
    return CommandError(f"{kind} failed on {host}: {error}")
