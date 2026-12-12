"""Identify transport failures preserved by broker exception chaining."""

from contextlib import suppress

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

with suppress(ImportError):
    from asyncssh import ConnectionLost

    _CONNECTION_LOSS += (ConnectionLost,)

with suppress(ImportError):
    from scrapli.exceptions import ScrapliConnectionError, ScrapliConnectionNotOpened

    _CONNECTION_LOSS += (ScrapliConnectionError, ScrapliConnectionNotOpened)

_NETMIKO_CHANNEL_ERRORS: tuple[type[Exception], ...] = ()
with suppress(ImportError):
    from netmiko.exceptions import ReadException, ReadTimeout, WriteException

    _NETMIKO_CHANNEL_ERRORS = (ReadException, ReadTimeout, WriteException)


def needs_liveness_check(error: Exception, handle: ConnectionHandle) -> bool:
    """Identify ambiguous failures that require a probe before reconnecting."""
    if isinstance(error, (BrokerTimeoutError, TimeoutError)):
        # Scrapli can close on timeout. Netmiko can time out on a dead channel.
        return True
    if handle.connection_type != "ssh" or handle.metadata.get("backend") != "netmiko":
        return False

    # Paramiko writes to a closed channel raise a bare OSError without errno.
    # Neither this nor a Netmiko channel error proves the session is dead.
    return any(
        (type(cause) is OSError and cause.errno is None)
        or type(cause) in _NETMIKO_CHANNEL_ERRORS
        for cause in (error, error.__cause__)
    )


def is_connection_loss(error: Exception) -> bool:
    """Inspect both the broker error and the driver error it wraps."""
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
        if isinstance(cause, _CONNECTION_LOSS):
            return True
    return False
