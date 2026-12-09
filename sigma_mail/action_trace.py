"""Opt-in timings for foreground Gmail actions. Never record request arguments."""

import imaplib
import logging
import os
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import TypeVar
from uuid import uuid4

logger = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass(frozen=True)
class ActionTrace:
    action: str
    id: str = field(default_factory=lambda: uuid4().hex[:8])
    started: float = field(default_factory=monotonic)

    def mark(self, stage: str, detail: str = "") -> None:
        logger.info(
            "GMAIL_TRACE id=%s action=%s stage=%s elapsed_ms=%.0f %s",
            self.id, self.action, stage, (monotonic() - self.started) * 1000, detail,
        )


current_action: ContextVar[ActionTrace | None] = ContextVar("current_action", default=None)


@dataclass
class _IMAPExchange:
    trace: ActionTrace
    command: str
    lines: int = 0
    read_seconds: float = 0


_imap_exchange: ContextVar[_IMAPExchange | None] = ContextVar("imap_exchange", default=None)


class TimedIMAP4SSL(imaplib.IMAP4_SSL):
    """Standard TLS transport with opt-in timings, never protocol contents.

    A response means a complete buffered line, not the first TCP packet.
    Socket timeouts, certificate validation and IMAP parsing are unchanged.
    """

    def send(self, data):
        exchange = _imap_exchange.get()
        if exchange is None:
            return super().send(data)
        started = monotonic()
        exchange.trace.mark("imap_send_start", f"command={exchange.command}")
        try:
            result = super().send(data)
        except Exception:
            exchange.trace.mark("imap_send_failed", f"command={exchange.command}")
            raise
        exchange.trace.mark(
            "imap_send_complete",
            f"command={exchange.command} duration_ms={(monotonic() - started) * 1000:.0f}",
        )
        return result

    def readline(self):
        exchange = _imap_exchange.get()
        if exchange is None:
            return super().readline()
        started = monotonic()
        try:
            line = super().readline()
        finally:
            exchange.read_seconds += monotonic() - started
        if line:
            exchange.lines += 1
            if exchange.lines == 1:
                exchange.trace.mark(
                    "imap_first_response_line", f"command={exchange.command}",
                )
        return line


def begin_action(action: str) -> ActionTrace | None:
    if os.environ.get("SIGMA_MAIL_ACTION_TRACE") != "1":
        return None
    trace = ActionTrace(action)
    trace.mark("button_click")
    return trace


def imap_call(command: str, call: Callable[..., T], *args, **kwargs) -> T:
    return _protocol_call("imap", command, call, *args, **kwargs)


def smtp_call(command: str, call: Callable[..., T], *args, **kwargs) -> T:
    return _protocol_call("smtp", command, call, *args, **kwargs)


def _protocol_call(protocol: str, command: str, call: Callable[..., T], *args, **kwargs) -> T:
    trace = current_action.get()
    if trace is None:
        return call(*args, **kwargs)
    started = monotonic()
    trace.mark(f"{protocol}_start", f"command={command}")
    status = "returned"
    exchange = _IMAPExchange(trace, command) if protocol == "imap" else None
    token = _imap_exchange.set(exchange)
    try:
        result = call(*args, **kwargs)
        if isinstance(result, tuple) and result and result[0] in ("OK", "NO", "BAD", "BYE"):
            status = result[0]
        elif isinstance(result, tuple) and result and isinstance(result[0], int):
            status = str(result[0])
        return result
    except Exception as error:
        status = type(error).__name__
        raise
    finally:
        _imap_exchange.reset(token)
        if exchange is not None:
            trace.mark(
                "imap_read_summary",
                f"command={command} lines={exchange.lines} read_wait_ms={exchange.read_seconds * 1000:.0f}",
            )
        trace.mark(f"{protocol}_response", f"command={command} status={status} duration_ms={(monotonic() - started) * 1000:.0f}")
