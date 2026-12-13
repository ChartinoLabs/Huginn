"""Identify transport failures preserved by broker exception chaining."""

import sys

import aiohttp

from huginn.brokers.exceptions import (
    ConnectionError as BrokerConnectionError,
    NotConnectedError,
    TimeoutError as BrokerTimeoutError,
)
from huginn.brokers.protocol import ConnectionHandle

_CONNECTION_LOSS: tuple[type[Exception], ...] = (
    NotConnectedError,
    BrokerConnectionError,
    ConnectionError,
    EOFError,
    aiohttp.ClientConnectionError,
)


def _loaded(module: str, *names: str) -> tuple[type[Exception], ...]:
    """Return a driver's exception types, or none if it isn't imported.

    An unimported driver can't have raised anything, and importing asyncssh
    here would print its deprecation warnings on every command.
    """
    loaded = sys.modules.get(module)
    return tuple(getattr(loaded, name) for name in names) if loaded else ()


def needs_liveness_check(error: Exception, handle: ConnectionHandle) -> bool:
    """Identify ambiguous failures that require a probe before reconnecting."""
    if isinstance(error, (BrokerTimeoutError, TimeoutError)):
        # Scrapli can close on timeout. Netmiko can time out on a dead channel.
        return True
    if handle.connection_type != "ssh" or handle.metadata.get("backend") != "netmiko":
        return False

    # Paramiko writes to a closed channel raise a bare OSError without errno.
    # Neither this nor a Netmiko channel error proves the session is dead.
    channel_errors = _loaded(
        "netmiko.exceptions", "ReadException", "ReadTimeout", "WriteException"
    )
    return any(
        (type(cause) is OSError and cause.errno is None)
        or type(cause) in channel_errors
        for cause in (error, error.__cause__)
    )


def is_connection_loss(error: Exception) -> bool:
    """Inspect both the broker error and the driver error it wraps."""
    connection_loss = (
        *_CONNECTION_LOSS,
        *_loaded("asyncssh", "ConnectionLost"),
        *_loaded(
            "scrapli.exceptions",
            "ScrapliConnectionError",
            "ScrapliConnectionNotOpened",
        ),
    )
    for cause in (error, error.__cause__):
        # aiohttp also groups timeouts and setup failures under connection errors.
        if isinstance(
            cause,
            (
                TimeoutError,
                aiohttp.ClientConnectorError,
                aiohttp.ServerFingerprintMismatch,
            ),
        ):
            return False
        if isinstance(cause, connection_loss):
            return True
    return False
