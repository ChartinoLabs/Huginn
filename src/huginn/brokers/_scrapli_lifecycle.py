"""Lifecycle helpers for safely tearing down Scrapli drivers.

Shared by the SSH and NETCONF brokers. This module avoids importing Scrapli
directly so it remains importable on minimal installs without Scrapli.
"""

import inspect
from contextlib import suppress
from typing import Any


def force_close_scrapli_driver(driver: Any) -> None:  # noqa: ANN401
    """Close a Scrapli driver's transport and channel without running on_close.

    Scrapli's ``driver.close()`` runs ``on_close`` hooks (such as acquiring a
    prompt and sending ``exit``) before closing ``transport`` and ``channel``.
    If ``driver.open()`` fails partway through or ``on_close`` raises or hangs
    on a dead session, the underlying transport and channel can stay open.
    Closing them directly releases sockets and file descriptors while
    tolerating already-closed or missing attributes.
    """
    for attr in ("transport", "channel"):
        with suppress(Exception):
            component = getattr(driver, attr, None)
            if component is None:
                continue
            close = getattr(component, "close", None)
            if callable(close):
                result = close()
                if inspect.iscoroutine(result):
                    result.close()
